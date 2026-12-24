"""按服务器配置为对话研究和 PPT 制作绑定相同的搜索与网页读取工具。"""
from integrations.web.http_webpage_reader import HttpWebpageReader
from integrations.web.browser_webpage_reader import BrowserWebpageReader
from integrations.web.fallback_webpage_reader import FallbackWebpageReader
from integrations.web.tavily.tavily_search_client import TavilySearchClient
from config.settings import PROJECT_ROOT
from integrations.documents.pdf_document_reader import PdfDocumentReader
from integrations.ocr.rapidocr_text_recognizer import RapidOcrTextRecognizer
from integrations.templates.pdfium_page_renderer import PdfiumPageRenderer
from models.documents.document_content import DocumentReadLimits
from tools.web.fetch_webpage_tool import create_fetch_webpage_tool
from tools.web.search_web_tool import create_search_web_tool


def web_tools(settings, search_http, page_http):
    """借用调用方管理的两个 HTTP 客户端，工具随当前任务使用。"""
    # Tavily 接口地址和密钥由配置注入，搜索连接由调用方管理。
    search_client = TavilySearchClient(client=search_http, api_key=settings.tavily_api_key,
                                       endpoint_url=settings.tavily_search_url,
                                       timeout_seconds=settings.web_search_timeout_seconds)
    search = create_search_web_tool(client=search_client)

    # HTTP 支持 HTML 和 PDF。读取失败时由禁用脚本的 Edge 再尝试网页。
    primary = HttpWebpageReader(client=page_http, timeout_seconds=settings.webpage_timeout_seconds,
                                max_download_bytes=settings.webpage_max_download_bytes)
    # Edge 在首次访问前禁用网页脚本和 Service Worker，读取失败时才会启动。
    browser = BrowserWebpageReader(timeout_seconds=settings.webpage_timeout_seconds,
                                   max_download_bytes=settings.webpage_max_download_bytes)
    # PDF 复用附件读取器的文字层、扫描页 OCR 和文档限额；OCR 模型首次使用时加载。
    pdf_reader = PdfDocumentReader(recognizer=RapidOcrTextRecognizer(model_directory=PROJECT_ROOT / "ocr-models"),
                                   renderer=PdfiumPageRenderer())
    pdf_limits = DocumentReadLimits(max_characters=settings.document_max_characters,
                                    max_blocks=settings.document_max_blocks, max_cells=settings.document_max_cells)
    webpage_reader = FallbackWebpageReader(primary=primary, browser=browser, pdf_reader=pdf_reader,
                                            pdf_limits=pdf_limits)
    return search, create_fetch_webpage_tool(reader=webpage_reader)
