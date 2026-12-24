"""离线验证时间条件从规划、工具到 Tavily，再到候选审查的传递。"""

import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from langchain_core.exceptions import OutputParserException
from langchain_core.messages import AIMessage
from pydantic import SecretStr, ValidationError

from agents.web.web_research_agent import WebResearchAgent
from integrations.web.tavily.tavily_search_client import TavilySearchClient
from models.web.research_contract import SearchPlan, SearchReview
from models.web.search_web_contract import SearchWebInput
from tools.web.search_web_tool import create_search_web_tool


@pytest.mark.asyncio
async def test_search_preserves_model_date_conditions():
    """用户同时询问事件年份及文章发布时间，模型计划的日期条件完整进入工具。"""
    planner = AsyncMock()
    plan = SearchPlan(query="今年G20峰会 近期报道", time_range="month")
    planner.ainvoke.return_value = plan
    model, tool = Mock(), AsyncMock()
    model.with_structured_output.side_effect = [planner, AsyncMock(), AsyncMock()]
    tool.ainvoke.return_value = {"items": []}
    agent = WebResearchAgent(model=model, search_tool=tool, query_prompt="查询", review_prompt="",
                             page_prompt="", page_retry_prompt="")
    await agent.search(question="今年的G20，查最近一个月的报道", feedback="")
    sent = tool.ainvoke.await_args.args[0]
    assert sent["query"] == plan.query and sent["time_range"] == "month"
    assert "当前日期：" in planner.ainvoke.await_args.args[0][1][1]


@pytest.mark.parametrize("values", [
    {"start_date": "2025-02-30"},
    {"start_date": "2026-01-01", "end_date": "2025-01-01"},
    {"time_range": "month", "start_date": "2025-01-01"},
    {"filter_by_published_date": True},
])
def test_invalid_search_dates_are_rejected(values):
    """无效日期和冲突范围在调用外部服务前被拒绝。"""
    with pytest.raises(ValidationError):
        SearchWebInput(query="测试", **values)


@pytest.mark.asyncio
async def test_planned_time_reaches_tavily_and_review():
    """模型计划经过公开工具到达 HTTP，日期和未知值进入两种审查路径。"""
    requests = []
    def respond(request):
        # 只保留 JSON 业务请求，避免记录授权请求头。
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"results": [
            {"url": "https://example.org/a", "title": "近期文章", "content": "摘要", "published_date": "2026-01-02"},
            {"url": "https://example.org/b", "title": "未知日期", "content": "摘要", "published_date": None}]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        search_client = TavilySearchClient(client=client, api_key=SecretStr("test"), endpoint_url="https://example.org/search")
        tool = create_search_web_tool(client=search_client)
        planner, reviewer = AsyncMock(), AsyncMock()
        planner.ainvoke.return_value = SearchPlan(query="AI 新闻", time_range="month", filter_by_published_date=True)
        reviewer.ainvoke.return_value = SearchReview(relevant_ids=["c1"])
        model = Mock()
        model.with_structured_output.side_effect = [planner, reviewer, AsyncMock()]
        agent = WebResearchAgent(model=model, search_tool=tool, query_prompt="查询", review_prompt="检查",
                                 page_prompt="", page_retry_prompt="")
        query, candidates = await agent.search(question="做一个关于最近一个月AI新闻的PPT", feedback="")
        review = await agent.review(question="最近一个月AI新闻", candidates=candidates)
    assert query == "AI 新闻"
    assert requests[0]["time_range"] == "month"
    assert requests[0]["filter_by_published_date"] is True
    assert requests[0]["include_published_date"] is True and requests[0]["auto_parameters"] is False
    assert candidates[0]["published_date"] == "2026-01-02" and candidates[1]["published_date"] is None
    assert "2026-01-02" in reviewer.ainvoke.await_args.args[0]
    assert review.relevant_ids == [candidates[0]["candidate_id"]]
    schema = tool.tool_call_schema.model_json_schema()
    assert "网页发布" in schema["properties"]["start_date"]["description"]


@pytest.mark.asyncio
async def test_historical_query_and_format_retry_preserve_time():
    """历史事件时间留在搜索词，格式重试仍返回完整时间计划。"""
    planner = AsyncMock()
    planner.ainvoke.side_effect = [OutputParserException("格式错误"), SearchPlan(query="2020年历史事件")]
    model = Mock()
    model.with_structured_output.side_effect = [planner, AsyncMock(), AsyncMock()]
    tool = AsyncMock()
    tool.ainvoke.return_value = {"items": []}
    agent = WebResearchAgent(model=model, search_tool=tool, query_prompt="查询", review_prompt="检查",
                             page_prompt="", page_retry_prompt="")
    await agent.search(question="介绍2020年发生的事件", feedback="")
    sent = tool.ainvoke.await_args.args[0]
    assert sent["query"] == "2020年历史事件"
    assert sent["start_date"] is None and sent["end_date"] is None and sent["time_range"] is None
    assert planner.ainvoke.await_count == 2


@pytest.mark.asyncio
async def test_review_format_recovery_keeps_candidate_date():
    """候选审查结构异常时，恢复调用仍能看到网页日期并还原真实编号。"""
    model = Mock()
    reviewer = AsyncMock()
    reviewer.ainvoke.side_effect = OutputParserException("格式错误")
    model.with_structured_output.side_effect = [AsyncMock(), reviewer, AsyncMock()]
    model.ainvoke = AsyncMock(return_value=AIMessage(content="选择：1"))
    agent = WebResearchAgent(model=model, search_tool=AsyncMock(), query_prompt="", review_prompt="## 候选编号恢复\n按编号选择",
                             page_prompt="", page_retry_prompt="")
    candidate = {"candidate_id": "source", "title": "报道", "snippet": "摘要",
                 "url": "https://example.org", "published_date": "2025-01-02"}
    result = await agent.review(question="最新报道", candidates=[candidate])
    assert "2025-01-02" in model.ainvoke.await_args.args[0][1][1]
    assert result.relevant_ids == ["source"]
