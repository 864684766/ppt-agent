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
    prompts = PROJECT_ROOT / "prompts/materials"
    return RequestAnalysisAgent(model=model, prompt=(prompts / "request_analysis.md").read_text(encoding="utf8"),
        skill_prompt=(prompts / "outline_skill_choice.md").read_text(encoding="utf8"),
        workspace_prompt=(prompts / "workspace_intent.md").read_text(encoding="utf8"),
        revision_prompt=(prompts / "presentation_revision_intent.md").read_text(encoding="utf8"))


async def workspace_intent(message: str):
    settings = Settings()
    async with httpx.AsyncClient() as client:
        model = create_langchain_model(base_url=settings.llm_base_url, api_key=settings.llm_api_key,
            model_name=settings.get_model("outline"), timeout_seconds=settings.llm_timeout_seconds,
            max_tokens=settings.llm_max_tokens, http_client=client)
        return await request_analyzer(model).workspace_intent(message)


@asynccontextmanager
async def production_agent(folder, progress, ask):
    settings = Settings()
    async with (
        httpx.AsyncClient() as client,
        httpx.AsyncClient(trust_env=settings.web_search_provider == "tavily") as search_http,
        create_webpage_http_client(verify_tls=settings.webpage_tls_verify) as page_http,
    ):
        search, fetch = web_tools(settings, search_http, page_http)
        def make_model(name):
            return create_langchain_model(base_url=settings.llm_base_url,api_key=settings.llm_api_key,
                model_name=name,timeout_seconds=settings.llm_timeout_seconds,max_tokens=settings.llm_max_tokens,http_client=client)

        async def vision(path, pages):
            if not settings.gotenberg_base_url or not settings.llm_vision_model or not pages:
                return []
            converter = GotenbergPdfConverter(client=client,base_url=settings.gotenberg_base_url,timeout_seconds=settings.gotenberg_timeout_seconds)
            pdf = await converter.convert(pptx_bytes=await asyncio.to_thread(path.read_bytes),file_name="template.pptx")
            images = await asyncio.to_thread(PdfiumPageRenderer().render,pdf_bytes=pdf,pages=pages,dpi=72)
            prompt = (PROJECT_ROOT/"prompts/templates/template_visual_analysis.md").read_text(encoding="utf8")
            analyzer = LangChainTemplateVisionAnalyzer(model=make_model(settings.llm_vision_model),prompt=prompt)
            results = []
            for image in images.images:
                progress("识别参考页视觉布局")
                observation = await analyzer.analyze(image_bytes=image.png_bytes,mime_type="image/png")
                results.append((image.page_number,observation.page_role,observation.role_evidence))
            return results

        model = make_model(settings.get_model("outline"))
        analysis = request_analyzer(model)
        yield PresentationAgent(folder, model, progress, ask, vision, request_analysis=analysis, search=search, fetch=fetch,
                                feedback_timeout_seconds=settings.llm_timeout_seconds,
                                renderer=PptMasterRenderer(PROJECT_ROOT / "skills"))


def build_operation(body):
    async def run(folder, progress, ask):
        progress("下载并校验所选模板")
        content = await download_template(body.template_key, Settings())
        await asyncio.to_thread(validate_office_package,content=content,file_format="pptx",max_uncompressed_bytes=100*1024*1024)
        path = folder/"template.pptx"
        await asyncio.to_thread(path.write_bytes,content)
        async with production_agent(folder,progress,ask) as agent:
            return await agent.build(path,body.outline)
    return run
