"""以替身提交提议，在真实图和 SSE 中验证审核，不启动 CLI、脚本或外部请求。"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from api.chat.chat_stream import stream_chat
from config.settings import PROJECT_ROOT, Settings
from workflows.materials.conversation_workflow.skill_review import resolve_access
from models.chat.chat_request import ChatSubmission
from models.skills.skill_review import SkillAccess
from models.skills.skill_decision import SkillActivation, SkillNextAction, SkillParameter
from workflows.materials.conversation_workflow.conversation_workflow import ConversationWorkflow


def build_graph(action, resolver=resolve_access, *, allow_web=None):
    """将给定提议、访问解析函数和联网限制交给图，记录通过审核的操作副本。"""
    request, skill = AsyncMock(), AsyncMock()
    request.analyze.return_value = SkillActivation(task={"allow_web": allow_web}, entry={
        "skill_id": "flyai", "resource_path": "SKILL.md", "content": "内部说明"})
    # 模型替身同样向工作流提供启用的操作清单。
    rules = Settings(_env_file=PROJECT_ROOT / "config/skill_operations.env").skill_operations
    skill.operations = {rule.name: rule for rule in rules}
    skill.decide.return_value = (["SKILL.md"], action)
    graph = ConversationWorkflow(request_agent=request, skill_agent=skill, resolve_skill_access=resolver,
        web_workflow=AsyncMock(), file_workflow=AsyncMock(), summary_agent=AsyncMock())
    # 替身只观察审核出口，记录通过次数，不替代权限判断。
    approved = Mock(wraps=graph._skill_review._approved)
    graph._skill_review._approved = approved
    return graph, skill, approved


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["允许一次", "始终允许", "不允许"])
async def test_hotel_review(answer, caplog):
    """用户截图中的查询触发精确授权。卡片只可消费一次，参数不进入公开消息和日志。"""
    caplog.set_level("INFO")
    action = SkillNextAction(operation="command", target="flyai", subcommand="search-hotel",
        parameters=[SkillParameter(label="城市", required=True, quote="东京", tokens=["--dest-name", "东京"])])
    graph, skill, approved = build_graph(action)
    runtime = SimpleNamespace(show_thinking=False, get_conversation_workflow=AsyncMock(return_value=graph))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(material_agent_runtime=runtime)))

    async def submit(message, **fields):
        """返回真实 SSE 最后一帧，模拟浏览器提交授权。"""
        frames = [frame async for frame in stream_chat(request, ChatSubmission(message=message, **fields))]
        return json.loads(frames[-1].split("data:", 1)[1])

    waiting = await submit("东京酒店", access_permissions={"scopes": ["network:web-research"]})
    card = waiting["waiting_question"]
    assert waiting["status"] == "awaiting_user" and not card["allow_free_text"]
    assert "flyai search-hotel" in card["question"] and card["permission_scope"].startswith("command:")
    assert "--dest-name" not in str(waiting) and "内部说明" not in str(waiting)
    approved.assert_not_called()
    fields = {"previous_task_id": waiting["task_id"], "permission_id": card["question_id"]}
    # 修改来源对象不能改变已经送审的参数。
    action.parameters[0].tokens[-1] = "其他地点"
    done = await submit(answer, **fields)
    assert done["status"] == "completed" and done["waiting_question"] is None
    assert (await submit(answer, **fields))["code"] == "invalid_permission"
    skill.decide.assert_awaited_once()
    if answer == "不允许":
        approved.assert_not_called()
        assert "拒绝" in done["notice"]
    else:
        approved.assert_called_once()
        assert approved.call_args.args[0].arguments == ["search-hotel", "--dest-name", "东京"]
    assert "--dest-name" not in caplog.text and "东京" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["read", "create", "modify", "delete"])
async def test_file_scope(operation):
    """直接访问和脚本间接访问同一文件共用范围，换文件必须重审。"""
    path = "E:/reports/test.txt"
    graph, _, _ = build_graph(SkillNextAction(operation=operation, target=path))
    waiting = await graph.run(thread_id="direct", question="处理报告")
    scope = waiting["permission_scope"]
    assert scope == f"file:{operation}:{path}"
    script = SkillNextAction(operation="script", target="scripts/report.py")
    accesses = (SkillAccess(operation, path, "处理报告"),)
    graph, _, approved = build_graph(script, lambda action, rule: accesses)
    done = await graph.run(thread_id="indirect", question="处理报告", access_permissions={"scopes": [scope]})
    assert done["status"] == "completed"
    approved.assert_called_once()
    accesses = (SkillAccess(operation, path + ".new", "处理报告"),)
    changed = await graph.run(thread_id="changed", question="处理报告", access_permissions={"scopes": [scope]})
    assert changed["status"] == "awaiting_user"
    accesses = ()
    stale = await graph.answer(thread_id="changed", question_id=changed["waiting_question"]["question_id"],
                               answer="允许一次")
    assert stale["status"] == "interrupted"
    approved.assert_called_once()


@pytest.mark.asyncio
async def test_multiple_effects():
    """每次只问一项，拒绝写入时整项提议不得放行。"""
    script = SkillNextAction(operation="script", target="scripts/report.py")
    accesses = (
        SkillAccess("api", "example.org", "发送查询条件"),
        SkillAccess("create", "E:/reports/test.txt", "保存结果"))
    graph, skill, approved = build_graph(script, lambda action, rule: accesses)
    first = await graph.run(thread_id="two", question="生成报告")
    assert first["permission_scope"].startswith("network:")
    second = await graph.answer(thread_id="two", question_id=first["waiting_question"]["question_id"], answer="允许一次")
    assert second["permission_scope"].startswith("file:create:")
    approved.assert_not_called()
    done = await graph.answer(thread_id="two", question_id=second["waiting_question"]["question_id"], answer="不允许")
    assert done["status"] == "completed"
    approved.assert_not_called()
    skill.decide.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["https://example.org/query", "https://user@example.org/query"])
async def test_full_access_cannot_override_denial(target):
    """明确禁网和无效目标都优先于客户端完全访问。"""
    graph, _, approved = build_graph(SkillNextAction(operation="api", target=target), allow_web=False)
    done = await graph.run(thread_id="blocked", question="测试", allow_web=False, access_permissions={"full_access": True})
    assert done["status"] == "interrupted" and done["waiting_question"] is None
    assert ("禁止联网" if "@" not in target else "无法确认") in done["message"]
    approved.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,target", [
    ("command", "new-tool"), ("api", "https://example.org/private-path"), ("mcp", "custom_tool")])
async def test_generic_review(operation, target):
    """陌生工具无需登记。调用范围与网络范围分开，卡片不公开接口路径。"""
    graph, _, approved = build_graph(SkillNextAction(operation=operation, target=target))
    waiting = await graph.run(thread_id="generic", question="处理任务")
    assert waiting["status"] == "awaiting_user"
    expected = "network" if operation == "api" else operation
    assert waiting["permission_scope"].startswith(expected + ":skill:")
    if operation == "api":
        assert "example.org" in waiting["waiting_question"]["question"]
        assert "private-path" not in str(waiting)
    approved.assert_not_called()


@pytest.mark.asyncio
async def test_remembered_query_and_changed_target():
    """同范围的长期授权可复用，换查询或换主机不能沿用。"""
    hotel = SkillNextAction(operation="command", target="flyai", subcommand="search-hotel")
    graph, _, approved = build_graph(hotel)
    first = await graph.run(thread_id="hotel", question="查酒店")
    permissions = {"scopes": [first["permission_scope"]]}
    again = await graph.run(thread_id="repeat", question="查酒店", access_permissions=permissions)
    assert again["status"] == "completed" and again["permission_scope"] is None
    approved.assert_called_once()
    flight = SkillNextAction(operation="command", target="flyai", subcommand="search-flight")
    graph, _, approved = build_graph(flight)
    changed = await graph.run(thread_id="flight", question="查航班", access_permissions=permissions)
    assert changed["status"] == "awaiting_user" and changed["permission_scope"] != first["permission_scope"]
    approved.assert_not_called()


@pytest.mark.asyncio
async def test_network_and_file_approved_in_order():
    """模拟受控脚本适配器，全部权限齐备才会到达一次审核出口。"""
    action = SkillNextAction(operation="script", target="scripts/report.py")
    accesses = (SkillAccess("api", "example.org", "发送条件"),
                      SkillAccess("create", "E:/reports/new.txt", "保存报告"))
    graph, skill, approved = build_graph(action, lambda action, rule: accesses)
    state = await graph.run(thread_id="both", question="准备报告")
    for expected in ("network:", "file:create:"):
        assert state["permission_scope"].startswith(expected)
        approved.assert_not_called()
        state = await graph.answer(thread_id="both", question_id=state["waiting_question"]["question_id"],
                                   answer="允许一次")
    assert state["status"] == "completed" and state["permission_scope"] is None
    approved.assert_called_once_with(action)
    skill.decide.assert_awaited_once()
