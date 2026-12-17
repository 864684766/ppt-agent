"""按服务器配置为对话研究和 PPT 制作绑定相同的搜索与网页读取工具。"""
from integrations.web.http_webpage_reader import HttpWebpageReader
from integrations.web.browser_webpage_reader import BrowserWebpageReader
from integrations.web.fallback_webpage_reader import FallbackWebpageReader
from integrations.web.tavily.tavily_search_client import TavilySearchClient
from tools.web.fetch_webpage_tool import create_fetch_webpage_tool
from tools.web.search_web_tool import create_search_web_tool


def web_tools(settings, search_http, page_http):
    """借用调用方管理的两个 HTTP 客户端，工具随当前任务使用。"""
    # Tavily 接口地址和密钥由配置注入，搜索连接由调用方管理。
    search_client = TavilySearchClient(client=search_http, api_key=settings.tavily_api_key,
                                       endpoint_url=settings.tavily_search_url,
                                       timeout_seconds=settings.web_search_timeout_seconds)
    search = create_search_web_tool(client=search_client)

    # 两种下载器只返回 HTML 和最终网址。HTTP 读取失败时，由 Edge 再尝试。
    primary = HttpWebpageReader(client=page_http, timeout_seconds=settings.webpage_timeout_seconds,
                                max_download_bytes=settings.webpage_max_download_bytes)
    # Edge 在首次访问前禁用网页脚本和 Service Worker，读取失败时才会启动。
    browser = BrowserWebpageReader(timeout_seconds=settings.webpage_timeout_seconds,
                                   max_download_bytes=settings.webpage_max_download_bytes)
    webpage_reader = FallbackWebpageReader(primary=primary, browser=browser)
    return search, create_fetch_webpage_tool(reader=webpage_reader)
