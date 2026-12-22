# search_web 调试说明

搜索使用 Tavily。服务启动时读取 `TAVILY_SEARCH_URL` 和本机 `TAVILY_API_KEY`，系统环境变量优先。查询模型根据用户问题和本地当前日期提出搜索词及可选网页发布时间条件。日期条件只约束网页发布时间，事件发生时间应留在搜索词中。

`time_range` 可选 day、week、month、year，`start_date` 和 `end_date` 使用 YYYY-MM-DD。两种范围不混用，默认均为空。`filter_by_published_date` 默认 false，true 时必须指定范围，Tavily 会同时排除日期未知的结果。用户限制发布时间时才严格过滤。搜索请求包含 `include_published_date=true`，不改变 `auto_parameters=false` 和 `search_depth=basic`。

搜索结果的 `published_date` 是 Tavily 估计的发布时间或更新时间，可能为 null，不代表正文中的事实日期，也不能保证准确。review 收到该字段；网页正文提炼仍根据正文核对事实时点。搜索摘要不是已读取的网页正文。

在 PyCharm 可依次在 `WebResearchAgent._plan_query`、`search_web`、`TavilySearchClient.search` 和 `WebResearchAgent.review` 打断点，检查搜索计划、请求体、候选日期和筛选结果。不要打印 API 密钥或授权请求头。LangSmith 查看查询模型的 Input 和 Output、`search_web` 的参数与结果及 review 的 Input。

离线验证运行 `uv run --locked --no-sync python -m pytest -q -s tests/test_search_time_strategy.py tests/test_tavily_endpoint.py`。真实搜索需要本机密钥，可能消耗 Tavily 额度，离线模型替身不验证真实模型是否正确理解时间要求。
