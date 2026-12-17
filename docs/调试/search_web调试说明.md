# search_web 调试说明

搜索使用 Tavily。服务启动时读取 `TAVILY_SEARCH_URL`（默认 `https://api.tavily.com/search`）及本机 `TAVILY_API_KEY`，系统环境变量优先。请求参数为搜索词和最大结果数，结果包含候选编号、标题、地址和摘要。摘要不能视为已读取的网页正文。

在 PyCharm 对 `TavilySearchClient.search` 或 `search_web` 打断点。离线验证运行 `uv run --locked python -m pytest -q tests/test_tavily_endpoint.py`。真实搜索会发送搜索词并可能消耗 Tavily 额度，需配置真实密钥，离线测试不代表网络服务已验证。
