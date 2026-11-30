"""制作澄清验证：委托决策、真实工具边界和缺少来源时的行为。"""
from unittest.mock import AsyncMock, Mock
import pytest
from agents.presentations.presentation_agent import PresentationAgent
from models.presentations.production_task import ClarificationDecision


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["你自己决定", "你来搜索对应数据然后填充"])
async def test_delegated_quarterly_chart(tmp_path, reply):
    url = "https://example.org/statistics"
    search = Mock(ainvoke=AsyncMock(return_value={"items": [{"url": url}]}))
    fetch = Mock(ainvoke=AsyncMock(return_value={"final_url": url, "text": "季度票价 Q1=100 Q2=120 Q3=140 Q4=110"}))
    renderer = Mock(replace_visual=AsyncMock(return_value=tmp_path / "out.pptx"))
    ask = AsyncMock(side_effect=[reply])
    agent = PresentationAgent(tmp_path, Mock(), Mock(), ask, renderer=renderer, search=search, fetch=fetch)
    agent.decide = AsyncMock(side_effect=[
        ClarificationDecision(action="search", text="国内机票 四季度 平均价格 元"),
        ClarificationDecision(action="answer", text="季度票价（元）\nQ1=100\nQ2=120\nQ3=140\nQ4=110", sources=[1]),
    ])
    agent.check = AsyncMock(return_value=("finished", 1))
    result = await agent._visual_page("source", [{"shapes": []}], 1, "pie", "按季度统计机票价格")
    assert result == ("finished", 1)
    assert renderer.replace_visual.await_args.args[-1].data["series"][0]["values"] == [100, 120, 140, 110]
    assert renderer.replace_visual.await_args.kwargs["sources"] == [url]
    ask.assert_awaited_once()
    search.ainvoke.assert_awaited_once()
    fetch.ainvoke.assert_awaited_once()


@pytest.mark.asyncio
async def test_delegated_style_decides_without_search(tmp_path):
    search = Mock(ainvoke=AsyncMock())
    agent = PresentationAgent(tmp_path, Mock(), Mock(), AsyncMock(return_value="你自己决定"), renderer=Mock(), search=search)
    agent.decide = AsyncMock(return_value=ClarificationDecision(action="answer", text="采用模板标题色并左对齐"))
    assert await agent._confirmation("优化排版", "标题怎么排？", []) == "采用模板标题色并左对齐"
    search.ainvoke.assert_not_awaited()
