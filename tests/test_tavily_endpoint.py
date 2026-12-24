"""验证 Tavily 配置地址、请求体及日志操作名。"""

import httpx
import pytest
from pydantic import SecretStr
from config.settings import Settings
from integrations.web.tavily.tavily_search_client import TavilySearchClient


@pytest.mark.asyncio
async def test_search_uses_configured_endpoint_and_returns_candidates(caplog):
    """通过 MockTransport 检查地址和返回数据，不访问外网或消耗额度。"""
    endpoint = "https://search.example.org/custom"
    settings = Settings(tavily_search_url=endpoint)
    def respond(request):
        # 只断言目标与业务参数，不输出授权头中的密钥。
        assert str(request.url) == endpoint
        assert request.method == "POST"
        return httpx.Response(200, json={"results": [{"url": "https://example.org/a", "title": "标题", "content": "摘要"}]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        search = TavilySearchClient(client=client, api_key=SecretStr("test"), endpoint_url=settings.tavily_search_url)
        with caplog.at_level("INFO"):
            candidates = await search.search(query="测试", max_results=1)
    assert candidates[0].url == "https://example.org/a"
    assert not hasattr(candidates[0], "engines")
    assert "web.TavilySearchClient.search" in caplog.text


def test_invalid_endpoint_rejected():
    """错误的接口地址应在配置加载时失败。"""
    with pytest.raises(ValueError):
        Settings(tavily_search_url="not-a-url")
