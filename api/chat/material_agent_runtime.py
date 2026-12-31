"""在应用生命周期内组装资料 Agent 和工作流，并持有其外部连接。"""

from contextlib import AsyncExitStack

import httpx
from langchain_core.language_models import BaseChatModel
from langchain_core.tools import BaseTool

from api.web_tools_runtime import web_tools
from agents.web.web_research_agent import WebResearchAgent
from agents.materials.material_summary_agent import MaterialSummaryAgent
from agents.materials.file_extraction_agent import FileExtractionAgent
from agents.materials.request_analysis_agent import RequestAnalysisAgent
from agents.materials.skill_agent import SkillAgent
from config.settings import PROJECT_ROOT, Settings
from domain.documents.document_file_reader import DocumentFileReader
from integrations.documents.document_reader_registry import create_document_readers
from integrations.ocr.rapidocr_text_recognizer import RapidOcrTextRecognizer
from integrations.templates.pdfium_page_renderer import PdfiumPageRenderer
from models.documents.document_content import DocumentReadLimits
from workflows.materials.material_collection_workflow import MaterialCollectionWorkflow
from workflows.materials.conversation_workflow.conversation_workflow import ConversationWorkflow
from integrations.llm.langchain_model_factory import create_langchain_model
from integrations.llm.model_http_logging import log_model_headers, log_model_request
from integrations.web.webpage_http_client import create_webpage_http_client
from integrations.skills.local_command import LocalCommandRunner
from integrations.skills.public_api import fetch_public_json
from integrations.skills.local_skill_catalog import LocalSkillCatalog
from integrations.skills.local_skill_reader import LocalSkillReader
from tools.skills.list_skills_tool import create_list_skills_tool
from tools.skills.read_skill_tool import create_read_skill_tool
from workflows.web.web_research_workflow.web_research_workflow import WebResearchWorkflow


class MaterialAgentRuntime:
    """应用启动时组装工作流；连接和内存检查点随应用关闭而释放。"""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._resources: AsyncExitStack | None = None
        self._web_research_workflow: WebResearchWorkflow | None = None
        self._conversation_workflow: ConversationWorkflow | None = None

    @property
    def show_thinking(self) -> bool:
        """是否允许当前运行时向SSE请求暴露标准推理块。"""
        return self._settings.llm_show_thinking

    async def start(self) -> None:
        """组装固定 Agent 和工作流；失败时关闭已创建的客户端，不发送模型请求。"""
        if self._resources is not None:
            raise RuntimeError("资料运行时已经启动。")
        async with AsyncExitStack() as resources:
            model_http, search_http, page_http = await self._create_http_clients(resources)
            web_research_workflow, conversation_workflow = self._create_workflow(model_http, search_http, page_http)
            # 初始化成功后，将客户端的关闭责任从临时资源栈转交给运行时。
            # 因此退出当前 async with 时客户端仍可复用，直到 close() 关闭它们。
            self._resources = resources.pop_all()
            self._web_research_workflow = web_research_workflow
            self._conversation_workflow = conversation_workflow

    async def _create_http_clients(self, resources: AsyncExitStack) -> tuple[httpx.AsyncClient, httpx.AsyncClient, httpx.AsyncClient]:
        """创建模型、搜索和网页客户端；由传入的资源栈在失败或退出时关闭。"""
        model_http_client = await resources.enter_async_context(httpx.AsyncClient(
            event_hooks={"request": [log_model_request], "response": [log_model_headers]}))
        # Tavily 使用系统代理；网页读取的 TLS 策略单独配置。
        search_http_client = await resources.enter_async_context(httpx.AsyncClient(
            trust_env=True))
        webpage_http_client = await resources.enter_async_context(
            create_webpage_http_client(verify_tls=self._settings.webpage_tls_verify))
        return model_http_client, search_http_client, webpage_http_client


    async def get_conversation_workflow(self) -> ConversationWorkflow:
        """返回启动时创建的对话工作流；调用方不能隐式启动资源。"""
        if self._conversation_workflow is None:
            raise RuntimeError("资料运行时尚未启动。")
        return self._conversation_workflow

    def _initialize_agents(
        self, model: BaseChatModel, search_tool: BaseTool,
    ) -> tuple[RequestAnalysisAgent, SkillAgent, WebResearchAgent, FileExtractionAgent, MaterialSummaryAgent]:
        """依次创建意图分析、技能决策、网页研究、文件提炼和资料汇总 Agent。"""
        prompt_directory = PROJECT_ROOT / "prompts"

        # 只创建对象：调用 analyze 时才会分析需求或读取技能目录。
        read_skill = create_read_skill_tool(reader=LocalSkillReader(directory=PROJECT_ROOT / "skills"))
        request_agent = RequestAnalysisAgent(
            model=model,
            prompt=(prompt_directory / "materials/request_analysis.md").read_text(encoding="utf-8"),
            read_skill=read_skill,
            list_skills=create_list_skills_tool(catalog=LocalSkillCatalog(directory=PROJECT_ROOT / "skills")),
        )
        # 两个 Agent 共享只读能力，但分别绑定自己的工具集合和提示词。
        skill_agent = SkillAgent(
            model=model, read_skill=read_skill,
            # 由同一份启动配置生成模型操作选项和运行时审核规则。
            operations=self._settings.skill_operations,
            # 公开接口只在逐项审核通过后才解析地址并访问。
            api_get=fetch_public_json,
            # 命令间接联网也必须使用已启用的网络权限项。缺少该项时拒绝联网。
            command_runner=LocalCommandRunner(
                self._settings.skill_cli_keys,
                next((rule.name for rule in self._settings.skill_operations if rule.kind == "network"), ""),
                skills_root=PROJECT_ROOT / "skills"),
            # 借用已有搜索工具及其固定服务地址，模型不能另选主机或读取密钥。
            search_tool=search_tool, search_endpoint=self._settings.tavily_search_url,
            max_model_calls=self._settings.skill_max_model_calls,
            prompt=(prompt_directory / "materials/skill_agent.md").read_text(encoding="utf-8"),
        )
        # 同一个网页研究 Agent 分别执行搜索、候选检查和正文提炼。
        web_agent = WebResearchAgent(
            model=model, search_tool=search_tool,
            query_prompt=(prompt_directory / "web/research_query.md").read_text(encoding="utf-8"),
            review_prompt=(prompt_directory / "web/research_review.md").read_text(encoding="utf-8"),
            page_prompt=(prompt_directory / "web/web_research_page.md").read_text(encoding="utf-8"),
            page_retry_prompt=(prompt_directory / "web/web_research_page_retry.md").read_text(encoding="utf-8"),
        )
        # 文件 Agent 在调用时才会读取附件并提炼；读取器单独组装以便复用。
        file_agent = FileExtractionAgent(
            model=model, file_reader=self._create_file_reader(),
            prompt=(prompt_directory / "materials/file_extraction.md").read_text(encoding="utf-8"),
        )
        # 汇总 Agent 接收已经提炼的资料，必要时生成大纲；此处只注入配置。
        summary_agent = MaterialSummaryAgent(
            model=model,
            prompt=(prompt_directory / "materials/material_summary.md").read_text(encoding="utf-8"),
            retry_prompt=(prompt_directory / "materials/material_summary_retry.md").read_text(encoding="utf-8"),
            output_tokens=self._settings.llm_max_tokens,
            batch_concurrency=self._settings.material_summary_concurrency,
        )
        return request_agent, skill_agent, web_agent, file_agent, summary_agent

    def _create_file_reader(self) -> DocumentFileReader:
        """组装格式读取器和大小限制；此时不读取文件或加载 OCR 模型。"""
        settings = self._settings
        readers = create_document_readers(
            recognizer=RapidOcrTextRecognizer(model_directory=PROJECT_ROOT / "ocr-models"),
            renderer=PdfiumPageRenderer(),
            gotenberg_base_url=settings.gotenberg_base_url,
            gotenberg_timeout_seconds=settings.gotenberg_timeout_seconds,
        )
        return DocumentFileReader(
            readers=readers,
            limits=DocumentReadLimits(
                max_characters=settings.document_max_characters,
                max_blocks=settings.document_max_blocks,
                max_cells=settings.document_max_cells,
            ),
            max_file_bytes=settings.upload_max_file_bytes,
            max_uncompressed_bytes=settings.upload_max_uncompressed_bytes,
        )

    def _create_workflow(self, model_http: httpx.AsyncClient, search_http: httpx.AsyncClient,
                         page_http: httpx.AsyncClient) -> tuple[WebResearchWorkflow, ConversationWorkflow]:
        """组装网页图和资料图；客户端由调用方持有，不在此发送请求。"""
        settings = self._settings
        # 创建共用模型和网页工具；客户端由 start 的资源栈统一关闭。
        model = create_langchain_model(
            base_url=settings.llm_base_url,
            api_key=settings.llm_api_key,
            model_name=settings.get_model("outline"),
            timeout_seconds=settings.llm_timeout_seconds,
            max_tokens=settings.llm_max_tokens,
            http_client=model_http,
            streaming=settings.llm_show_thinking,
        )
        search_tool, fetch_tool = web_tools(settings, search_http, page_http)

        # 先创建各个 Agent，再将它们交给负责决定执行顺序的工作流。
        request_agent, skill_agent, web_agent, file_agent, summary_agent = self._initialize_agents(model, search_tool)
        web_research_workflow = WebResearchWorkflow(
            web_agent=web_agent,
            fetch_tool=fetch_tool,
            material_summary_agent=summary_agent,
            target_count=settings.research_target_source_count,
            max_attempts=settings.research_max_search_rounds,
            max_pages=settings.research_max_web_pages,
            extraction_concurrency=settings.research_extraction_concurrency,
        )
        # 文件流程只处理附件；上层对话流程负责意图分析和分支调度。
        file_workflow = MaterialCollectionWorkflow(file_agent=file_agent)
        conversation_workflow = ConversationWorkflow(
            request_agent=request_agent,
            skill_agent=skill_agent,
            web_workflow=web_research_workflow,
            file_workflow=file_workflow,
            summary_agent=summary_agent,
            target_count=settings.research_target_source_count,
        )
        return web_research_workflow, conversation_workflow

    async def close(self) -> None:
        """服务停止时关闭连接；进程内检查点也随工作流实例失效。"""
        if self._resources is not None:
            await self._resources.aclose()
        self._resources = None
        self._web_research_workflow = None
        self._conversation_workflow = None
