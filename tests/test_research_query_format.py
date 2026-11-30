"""验证明确主题的首轮查询和模型格式失败的恢复边界。"""

from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.exceptions import OutputParserException
from langchain_core.messages import AIMessage
from config.settings import PROJECT_ROOT

from agents.web.research_query_agent import ResearchQueryAgent
from models.web.research_contract import SearchPlan


@pytest.mark.asyncio
@pytest.mark.parametrize("feedback,failures", [("", 0), ("补充权威来源", 1), ("补充权威来源", 2)])
async def test_query_format_recovery(feedback: str, failures: int) -> None:
    planner = AsyncMock()
    planner.ainvoke.side_effect = [OutputParserException("invalid")] * failures + [SearchPlan(query="健身 指南")]
    model = Mock()
    model.with_structured_output.return_value = planner
    tool = AsyncMock()
    tool.ainvoke.return_value = {"items": []}
    agent = ResearchQueryAgent(model=model, tool=tool, prompt="生成搜索词")
    attempt = agent.search(question="做一个关于健身的PPT", feedback=feedback)
    if failures == 2:
        with pytest.raises(OutputParserException):
            await attempt
        tool.ainvoke.assert_not_awaited()
    else:
        expected = "健身 指南" if feedback else "健身"
        assert await attempt == (expected, [])
        tool.ainvoke.assert_awaited_once_with({"query": expected, "max_results": 5})
    assert planner.ainvoke.await_count == (2 if feedback else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("reply,valid", [("搜索词：健康饮食科普 膳食指南", True), ("没有搜索词", False)])
async def test_clarified_topic_recovers_query(reply: str, valid: bool) -> None:
    model = Mock()
    planner = AsyncMock()
    planner.ainvoke.side_effect = OutputParserException("invalid")
    model.with_structured_output.return_value = planner
    model.ainvoke = AsyncMock(return_value=AIMessage(content=reply))
    tool = AsyncMock()
    tool.ainvoke.return_value = {"items": []}
    prompt = (PROJECT_ROOT / "prompts/web/research_query.md").read_text(encoding="utf-8")
    agent = ResearchQueryAgent(model=model, tool=tool, prompt=prompt)
    context = "上一轮主题：做一个关于饮食方面的PPT\n本轮需要补充：健康饮食科普类的，并且允许你联网搜索"
    call = agent.search(question=context, feedback="")
    if valid:
        await call
        tool.ainvoke.assert_awaited_once_with({"query": "健康饮食科普 膳食指南", "max_results": 5})
    else:
        with pytest.raises(OutputParserException):
            await call
        tool.ainvoke.assert_not_awaited()
    assert context in model.ainvoke.await_args.args[0][1][1]
