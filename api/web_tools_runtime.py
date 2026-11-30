"""按服务器配置为对话研究和 PPT 制作绑定相同的搜索与网页读取工具。"""
from domain.web.web_search_contract import WebSearchClient
from integrations.web.http_webpage_reader import HttpWebpageReader
from integrations.web.browser_webpage_reader import BrowserWebpageReader
from integrations.web.fallback_webpage_reader import FallbackWebpageReader
from integrations.web.searxng.searxng_search_client import SearxngSearchClient
from integrations.web.tavily.tavily_search_client import TavilySearchClient
from tools.web.fetch_webpage_tool import create_fetch_webpage_tool
from tools.web.search_web_tool import create_search_web_tool


def web_tools(settings, search_http, page_http):
    """借用调用方管理的两个 HTTP 客户端，工具随当前任务使用。"""
    # 宿主按配置选择供应商，工具接口不变；SearXNG使用其服务端默认引擎。
    search_client: WebSearchClient
    if settings.web_search_provider == "tavily":
        search_client = TavilySearchClient(client=search_http, api_key=settings.tavily_api_key,
                                           timeout_seconds=settings.web_search_timeout_seconds)
    else:
        search_client = SearxngSearchClient(client=search_http, base_url=settings.searxng_base_url,
                                            timeout_seconds=settings.web_search_timeout_seconds)
    search = create_search_web_tool(client=search_client)

    # HttpWebpageReader 返回网页读取器对象；调用时访问地址并提取内容。
    # 下载字节数和等待时间均受配置限制。
    # search_http、page_http 由上层管理和关闭，此处只借用连接。
    reader = HttpWebpageReader(client=page_http, timeout_seconds=settings.webpage_timeout_seconds,
                               max_download_bytes=settings.webpage_max_download_bytes)
    # HTTP被拒绝或没有正文时，可用本机Edge执行脚本后读取；不使用用户浏览器的登录会话。
    webpage_reader = (FallbackWebpageReader(primary=reader, browser=BrowserWebpageReader(
        timeout_seconds=settings.webpage_timeout_seconds, max_download_bytes=settings.webpage_max_download_bytes))
        if settings.webpage_browser_fallback else reader)

    return search, create_fetch_webpage_tool(reader=webpage_reader)
