"""验证大纲引用编号出错后的恢复及失败边界，不调用真实模型。"""

from unittest.mock import AsyncMock

import pytest

from agents.materials.material_summary_agent import MaterialSummaryAgent, MaterialSummaryOutputError
from domain.materials.outline_stream import outline_stream
from models.materials.material_summary import MaterialOutlineDraft


def draft(issue_reference: str) -> MaterialOutlineDraft:
    """创建模型响应。issue_reference 是问题引用的编号，允许模拟正确和错误输出。"""
    return MaterialOutlineDraft.model_validate({
        "title": "补充内容", "sections": [{"title": "应急信息", "keys": ["k1"]}],
        "issues": [{"type": "content_gap", "message": "资料适用范围需要核实。", "point_ids": [issue_reference]}],
    })


@pytest.mark.asyncio
async def test_wrong_issue_key_retries_and_keeps_real_reference():
    """模型先将 k1 错填为问题引用，重试给出 p1 后，保留正文与问题。"""
    agent = MaterialSummaryAgent.__new__(MaterialSummaryAgent)
    agent._final_prompt = "安排页面"
    agent._prompt = "汇总"
    agent._outline_model = AsyncMock()
    agent._model = AsyncMock()
    agent._invoke_with_retry = AsyncMock(side_effect=[draft("k1"), draft("p1")])
    result = await agent._call("补充原页", [{"content": "可核对的事实", "point_ids": ["p1"]}],
                               {"p1"}, final=True)
    assert result.outline.slides[0].bullets[0].content == "可核对的事实"
    assert result.issues[0].point_ids == ["p1"]
    assert agent._invoke_with_retry.await_count == 2
    assert "issues.point_ids" in agent._invoke_with_retry.await_args.args[1]


@pytest.mark.asyncio
async def test_repeated_invalid_reference_fails_without_guessing():
    """模型两次引用无效时明确失败，不将 k1 自动改成可能不对应的 p1。"""
    agent = MaterialSummaryAgent.__new__(MaterialSummaryAgent)
    agent._final_prompt = "安排页面"
    agent._prompt = "汇总"
    agent._outline_model = AsyncMock()
    agent._model = AsyncMock()
    agent._invoke_with_retry = AsyncMock(side_effect=[draft("k1"), draft("k1")])
    with pytest.raises(MaterialSummaryOutputError):
        await agent._call("补充原页", [{"content": "事实", "point_ids": ["p1"]}], {"p1"}, final=True)
    assert agent._invoke_with_retry.await_count == 2


@pytest.mark.asyncio
async def test_streaming_outline_also_retries_invalid_issue_reference():
    """聊天接口启用流式大纲时，同样重新请求模型并校验最终问题编号。"""
    agent = MaterialSummaryAgent.__new__(MaterialSummaryAgent)
    agent._final_prompt = "安排页面"
    agent._prompt = "汇总"
    agent._outline_model = AsyncMock()
    agent._model = AsyncMock()
    agent._stream_outline = AsyncMock(side_effect=[draft("k1"), draft("p1")])
    token = outline_stream.set(lambda outline: None)
    try:
        result = await agent._call("补充原页", [{"content": "事实", "point_ids": ["p1"]}],
                                   {"p1"}, final=True, identifiers=object())
    finally:
        outline_stream.reset(token)
    assert result.issues[0].point_ids == ["p1"]
    assert agent._stream_outline.await_count == 2
