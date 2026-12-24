# search_web 调试说明

搜索使用 Tavily。服务启动时读取 `TAVILY_SEARCH_URL` 和本机 `TAVILY_API_KEY`，系统环境变量优先。查询模型根据用户问题和本地当前日期提出搜索词及可选网页发布时间条件。意图分析接收本地日期 current_date（YYYY-MM-DD）。搜索规划模型根据本地日期解释时间意图，程序校验日期格式和参数组合，格式或校验失败时重试一次；程序不再单独核对事件年份，也不强制删除时间条件。搜索规划按用户的时间单位和口径换算相对时间，将具体时点或区间写入 query。口径未明时参考上下文和领域惯例。活动时间依赖外部事实时先检索确认。用户限定的发布范围必须保留，严格过滤只用于明确的严格发布限制。近期发展或变化优先由模型选择网页发布时间范围，历史及长期有效资料可以不限日期。模型可根据反馈调整自选范围，但下一轮不接收上轮具体日期参数，无法保证放宽。候选审核用估计网页日期辅助判断，事实时间待正文核实。近一年是滚动窗口，不等于自然年。可唯一确定的事件年份写入搜索词。检查 query 的时点或区间是否符合用户要求的单位、跨度和完整性，网页日期参数可以为空。对照查询模型原始输出与 search_web 输入，检查模型判断和程序校验后的实际参数。

`time_range` 可选 day、week、month、year，`start_date` 和 `end_date` 使用 YYYY-MM-DD。两种范围不混用，默认均为空。`filter_by_published_date` 默认 false，true 时必须指定范围，Tavily 会同时排除日期未知的结果。用户限制发布时间时才严格过滤。搜索请求包含 `include_published_date=true`，不改变 `auto_parameters=false` 和 `search_depth=basic`。

搜索结果的 `published_date` 是 Tavily 估计的发布时间或更新时间，可能为 null，不代表正文中的事实日期，也不能保证准确。review 收到该字段；网页正文提炼仍根据正文核对事实时点。搜索摘要不是已读取的网页正文。

在 PyCharm 可依次在 `WebResearchAgent._plan_query`、`search_web`、`TavilySearchClient.search` 和 `WebResearchAgent.review` 打断点，检查搜索计划、请求体、候选日期和筛选结果。不要打印 API 密钥或授权请求头。LangSmith 查看查询模型的 Input 和 Output、`search_web` 的参数与结果及 review 的 Input。

离线验证运行 `uv run --locked --no-sync python -m pytest -q -s tests/test_search_time_strategy.py tests/test_tavily_endpoint.py`。真实搜索需要本机密钥，可能消耗 Tavily 额度，离线模型替身不验证真实模型是否正确理解时间要求。
