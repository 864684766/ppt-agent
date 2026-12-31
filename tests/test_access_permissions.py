"""用真实 LangGraph 暂停和恢复，隔离模型、网络和子进程。"""

from unittest.mock import AsyncMock

import pytest

from config.settings import PROJECT_ROOT, Settings

from domain.materials.material_outline_draft import draft_from_material_points
from models.materials.request_analysis import RequestAnalysis, RequestAnalysisResult
from workflows.materials.conversation_workflow.conversation_workflow import ConversationWorkflow
from workflows.materials.conversation_workflow.access_permissions import WEB_SCOPE, request_file_access


def build_web_graph():
    """用网页替身验证真实授权暂停和恢复，返回工作流与可核对调用次数的检索器。"""
    request, web, summary = AsyncMock(), AsyncMock(), AsyncMock()
    request.analyze.return_value = RequestAnalysisResult(status="completed", message="完成", error_code=None,
        plan=RequestAnalysis(source_mode="web", topic="旅行"))
    web.run.return_value = {"report": None, "page_extractions": [{
        "candidate_id": "p", "points": [{"content": "交通", "candidate_ids": ["p"]}]}]}
    summary.summarize.side_effect = lambda **kwargs: draft_from_material_points(kwargs["points"])
    return ConversationWorkflow(request_agent=request, web_workflow=web, file_workflow=AsyncMock(),
                                summary_agent=summary), web


@pytest.mark.asyncio
async def test_permission_sse():
    """模拟前端两次提交，验证 SSE 保持原编号、只接受匹配卡片且不公开内部授权表。"""
    import json
    from types import SimpleNamespace

    from api.chat.chat_stream import stream_chat
    from models.chat.chat_request import ChatSubmission

    graph, web = build_web_graph()
    runtime = SimpleNamespace(show_thinking=False, get_conversation_workflow=AsyncMock(return_value=graph))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(material_agent_runtime=runtime)))

    async def submit(message, **fields):
        """将选项文字和编号送入真实事件生成器，取最后一帧的公开数据。"""
        frames = [frame async for frame in stream_chat(request, ChatSubmission(message=message, **fields))]
        return json.loads(frames[-1].split("data:", 1)[1])

    waiting = await submit("查旅行资料")
    assert waiting["waiting_question"]["permission_scope"] == WEB_SCOPE
    task = waiting["task_id"]
    fields = {"previous_task_id": task, "permission_id": waiting["waiting_question"]["question_id"]}
    assert (await submit("随便", **fields))["code"] == "invalid_permission"
    web.run.assert_not_awaited()
    done = await submit("允许一次", **fields)
    assert done["task_id"] == task and done["status"] == "completed"
    assert (await submit("允许一次", **fields))["code"] == "invalid_permission"
    web.run.assert_awaited_once()


@pytest.mark.asyncio
async def test_concurrent_answer():
    """模拟用户双击同一按钮，只有先到的请求能消费本次授权。"""
    import asyncio

    graph, web = build_web_graph()
    waiting = await graph.run(thread_id="double", question="查询旅行资料")
    answers = await asyncio.gather(*(graph.answer(thread_id="double", answer="允许一次",
                                   question_id=waiting["waiting_question"]["question_id"]) for _ in range(2)),
                                   return_exceptions=True)
    assert sum(isinstance(item, ValueError) for item in answers) == 1
    web.run.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["single", "parallel", "file_then_web"])
async def test_network_pause(order):
    """按来源顺序验证联网前暂停、拒绝停止、批准一次及跨轮隔离。"""

    request, web, files, summary = AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock()
    request.analyze.return_value = RequestAnalysisResult(status="completed", message="完成", error_code=None,
        plan=RequestAnalysis(source_mode="web" if order == "single" else "both", execution_order=order, topic="旅行"))
    web.run.return_value = {"report": None, "page_extractions": [{
        "candidate_id": "p", "points": [{"content": "交通", "candidate_ids": ["p"]}]}]}
    # 双来源采用完整附件提炼契约，保证批准后可进入真实汇总和来源映射。
    attachment = {} if order == "single" else {"file_name": "行程.txt", "file_content": b"demo"}
    files.collect.return_value = {"file": {"status": "completed", "file_name": "行程.txt",
        "points": [{"content": "旅行", "block_ids": ["b1"]}], "warnings": [], "pages_without_text": [],
        "processed_characters": 2, "total_characters": 2, "report": None}}
    summary.summarize.side_effect = lambda **kwargs: draft_from_material_points(kwargs["points"])
    graph = ConversationWorkflow(request_agent=request, web_workflow=web, file_workflow=files, summary_agent=summary)
    for task, answer in [("deny", "不允许"), ("once", "允许一次")]:
        waiting = await graph.run(thread_id=task, question="查旅行资料", **attachment)
        assert waiting["permission_scope"] == WEB_SCOPE and waiting["status"] == "awaiting_user"
        web.run.assert_not_awaited()
        summary.summarize.assert_not_awaited()
        if order == "parallel":
            files.collect.assert_not_awaited()
        done = await graph.answer(thread_id=task, question_id=waiting["waiting_question"]["question_id"], answer=answer)
        assert done["permission_scope"] is None and done["status"] == "completed"
        if answer == "允许一次":
            assert done["outline"]
    web.run.assert_awaited_once()
    assert files.collect.await_count == {"single": 0, "parallel": 1, "file_then_web": 2}[order]
    assert request.analyze.await_count == 2
    follow = await graph.run(thread_id="another", question="再查一次", **attachment)
    assert follow["status"] == "awaiting_user"


@pytest.mark.parametrize("operation", ["read", "create", "modify", "delete"])
def test_file_permissions_are_specific(operation):
    """按工具名匹配，同一工具跨文件生效，不同操作和网页权限彼此独立。"""
    state = {"status": "running", "permission_scope": None, "access_permissions": {"scopes": [WEB_SCOPE]}}
    # 测试与宿主从同一清单取得启用的文件动作。
    rules = Settings(_env_file=PROJECT_ROOT / "config/skill_operations.env").skill_operations
    labels = {rule.name: rule.label for rule in rules if rule.kind == "file"}
    waiting = request_file_access(state, operation, "sample.txt", labels=labels, purpose="测试")
    assert waiting["status"] == "awaiting_user"
    state["access_permissions"]["scopes"] = [waiting["permission_scope"]]
    for candidate in ("read", "create", "modify", "delete"):
        decision = request_file_access(state, candidate, "sample.txt", labels=labels, purpose="测试")
        assert (decision is None) == (operation == candidate)
    assert request_file_access(state, operation, "other.txt", labels=labels, purpose="测试") is None
    state["access_permissions"] = {"full_access": True}
    assert request_file_access(state, operation, "sample.txt", labels=labels, purpose="测试") is None


def test_file_unknown_action_rejected():
    """完全访问也不能扩大支持的操作集合。"""
    with pytest.raises(ValueError):
        request_file_access({"access_permissions": {"full_access": True}}, "unknown", "sample.txt", labels={}, purpose="测试")
