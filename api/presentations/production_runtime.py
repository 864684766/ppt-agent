"""把当前服务器配置的模型、转换和模板下载能力注入单次制作任务。"""
import asyncio
from contextlib import asynccontextmanager
import httpx

from agents.materials.request_analysis_agent import RequestAnalysisAgent
from integrations.presentations.ppt_master_renderer import PptMasterRenderer
from agents.presentations.presentation_agent import PresentationAgent
from api.web_tools_runtime import web_tools
from integrations.web.webpage_http_client import create_webpage_http_client
from api.templates.template_download import download_template
from config.settings import PROJECT_ROOT, Settings
from integrations.llm.langchain_model_factory import create_langchain_model
from integrations.templates.gotenberg_converter import GotenbergPdfConverter
from integrations.templates.langchain_template_vision import LangChainTemplateVisionAnalyzer
from integrations.templates.pdfium_page_renderer import PdfiumPageRenderer
from domain.uploads.office_package_validation import validate_office_package


def request_analyzer(model):
    """用传入的模型和项目提示词构造需求分析 Agent，不在此处发起模型请求。

    model 是已创建的模型客户端；返回的 Agent 可用于工作区消息和制作修改意图分析。
    提示词文件无法读取时，文件异常向调用方传播。
    """
    prompts = PROJECT_ROOT / "prompts/materials"
    # 分别读取需求分析、技能选择、工作区分类和成品修改所需的提示词。
    return RequestAnalysisAgent(model=model, prompt=(prompts / "request_analysis.md").read_text(encoding="utf8"),
        skill_prompt=(prompts / "outline_skill_choice.md").read_text(encoding="utf8"),
        workspace_prompt=(prompts / "workspace_intent.md").read_text(encoding="utf8"),
        revision_prompt=(prompts / "presentation_revision_intent.md").read_text(encoding="utf8"))


async def workspace_intent(message: str):
    """分析工作区中的一条 message，返回需求分析 Agent 的分类结果。

    每次调用读取当前配置，并在临时 HTTP 客户端的生命周期内完成模型请求；
    模型或配置错误向调用方传播，退出 async with 时关闭客户端。
    """
    settings = Settings()
    # 该客户端供本次模型请求使用，和下面制作任务中创建的客户端相互独立。
    async with httpx.AsyncClient() as client:
        # 使用大纲任务配置的模型，再将它注入需求分析 Agent。
        model = create_langchain_model(base_url=settings.llm_base_url, api_key=settings.llm_api_key,
            model_name=settings.get_model("outline"), timeout_seconds=settings.llm_timeout_seconds,
            max_tokens=settings.llm_max_tokens, http_client=client)
        return await request_analyzer(model).workspace_intent(message)


@asynccontextmanager
async def production_agent(folder, progress, ask):
    """为一次制作或修改任务组装 Agent，并在任务结束时关闭其 HTTP 客户端。

    folder 是任务工作目录；progress 是进度回调；ask 是等待用户回答的异步回调。
    用 `async with production_agent(...) as agent` 使用：yield 将 Agent 交给调用方，
    调用方离开代码块后恢复执行并关闭客户端；异常也会触发上下文的资源清理。
    Agent 内的视觉分析、搜索和网页读取能力按实际调用触发，不在组装时请求服务。
    """
    settings = Settings()
    # 三个客户端分别用于模型及转换服务、搜索服务、网页读取。
    # 搜索使用 Tavily 时允许读取系统代理；网页客户端的 TLS 校验由独立配置控制。
    # 它们由此上下文管理，不能在退出上下文后继续供该 Agent 使用。
    async with (
        httpx.AsyncClient() as client,
        httpx.AsyncClient(trust_env=settings.web_search_provider == "tavily") as search_http,
        create_webpage_http_client(verify_tls=settings.webpage_tls_verify) as page_http,
    ):
        # web_tools 借用搜索和网页客户端构造工具；这里仅组装，不执行搜索。
        search, fetch = web_tools(settings, search_http, page_http)
        def make_model(name):
            """用当前配置和共享客户端构造指定名称的模型，供本任务复用。"""
            return create_langchain_model(base_url=settings.llm_base_url,api_key=settings.llm_api_key,
                model_name=name,timeout_seconds=settings.llm_timeout_seconds,max_tokens=settings.llm_max_tokens,http_client=client)

        async def vision(path, pages):
            """识别 path 中指定 pages 的视觉布局，返回 (页码, 角色, 依据) 列表。

            未配置转换服务、视觉模型或没有目标页时返回空列表；转换或分析失败向上传播。
            这是注入 Agent 的回调，只有 Agent 实际调用时才执行下面的转换和识别。
            """
            if not settings.gotenberg_base_url or not settings.llm_vision_model or not pages:
                return []
            # 先在线程中读取 PPTX 字节，再通过 Gotenberg 转为 PDF。
            converter = GotenbergPdfConverter(client=client,base_url=settings.gotenberg_base_url,timeout_seconds=settings.gotenberg_timeout_seconds)
            pdf = await converter.convert(pptx_bytes=await asyncio.to_thread(path.read_bytes),file_name="template.pptx")
            # 将指定 PDF 页渲染为图片；dpi=72 是图片渲染分辨率。
            images = await asyncio.to_thread(PdfiumPageRenderer().render,pdf_bytes=pdf,pages=pages,dpi=72)
            # 为视觉模型加载提示词，每张图片分别分析，并保留页码以便对应原页面。
            prompt = (PROJECT_ROOT/"prompts/templates/template_visual_analysis.md").read_text(encoding="utf8")
            analyzer = LangChainTemplateVisionAnalyzer(model=make_model(settings.llm_vision_model),prompt=prompt)
            results = []
            for image in images.images:
                progress("识别参考页视觉布局")
                observation = await analyzer.analyze(image_bytes=image.png_bytes,mime_type="image/png")
                results.append((image.page_number,observation.page_role,observation.role_evidence))
            return results

        # 构造大纲模型和需求分析 Agent，再将它们与回调、工具及渲染器交给制作 Agent。
        model = make_model(settings.get_model("outline"))
        analysis = request_analyzer(model)
        # yield 暂停这里，把 Agent 交给 async with 的调用方；任务完成后再关闭上面的客户端。
        yield PresentationAgent(folder, model, progress, ask, vision, request_analysis=analysis, search=search, fetch=fetch,
                                feedback_timeout_seconds=settings.llm_timeout_seconds,
                                renderer=PptMasterRenderer(PROJECT_ROOT / "skills"))


def build_operation(body):
    """根据制作请求 body 创建并返回异步任务函数 run，此时尚未下载或生成文件。

    返回的函数接收任务目录、进度回调和用户提问回调，供任务管理器稍后执行。
    body 由内部函数引用，因此执行时可以读取本次请求的模板编号与大纲。
    """
    async def run(folder, progress, ask):
        """下载和校验模板，再使用任务专属 Agent 制作；返回生成文件路径和页数。"""
        progress("下载并校验所选模板")
        # template_key 是对象存储中的模板编号；下载失败时异常交给任务管理器处理。
        content = await download_template(body.template_key, Settings())
        # 在线程中检查 PPTX 压缩包和解压大小，避免同步文件处理阻塞事件循环。
        await asyncio.to_thread(validate_office_package,content=content,file_format="pptx",max_uncompressed_bytes=100*1024*1024)
        path = folder/"template.pptx"
        # 将本次下载的模板放入任务目录，供后续解析和渲染使用。
        await asyncio.to_thread(path.write_bytes,content)
        # 上下文中创建并使用 Agent；build 完成或抛错后都会关闭该任务的 HTTP 客户端。
        async with production_agent(folder,progress,ask) as agent:
            return await agent.build(path,body.outline)
    # 返回函数本身，任务管理器调用 run(...) 时上述制作步骤才会执行。
    return run
