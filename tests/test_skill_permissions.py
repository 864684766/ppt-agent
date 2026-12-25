"""用真实 LangGraph 暂停和恢复，隔离模型、网络和子进程。"""

from unittest.mock import AsyncMock, Mock

import pytest

from domain.skills.skill_operations import CALCULATOR, check_call
from models.materials.material_summary import SkillOutlineCopy
from models.materials.request_analysis import RequestAnalysis, RequestAnalysisResult
from models.skills.skill_plan import SkillCall, SkillPlan
from workflows.materials.conversation_workflow.conversation_workflow import ConversationWorkflow
from workflows.materials.conversation_workflow.skill_steps import SkillSteps
from workflows.materials.conversation_workflow.skill_steps import _permission


def build_graph(plan: SkillPlan):
    """按指定计划组装测试图，同时返回执行器和摘要替身以核对真实调用次数及参数。"""
    request = AsyncMock()
    request.analyze.return_value = RequestAnalysisResult(
        status="completed", message="完成", error_code=None,
        plan=RequestAnalysis(skill_id=CALCULATOR, source_mode="existing", topic_relation="new", topic="健身"),
    )
    entry, reader, planner, summary = AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock()
    entry.ainvoke.return_value = {"content": "参考 references/FORMULAS.md"}
    reader.ainvoke.return_value = {"content": "参考公式"}
    planner.plan.return_value = plan
    executor = Mock()
    executor.execute = AsyncMock(return_value="BMI: 22.9")
    executor.save.return_value = "data/skill-reports/demo.txt"
    summary.prepare_skill_outline.return_value = SkillOutlineCopy.model_validate(
        {"title": "健身", "slides": [{"title": "体重指数", "bullets": ["BMI 22.9"]}]})
    graph = ConversationWorkflow(request_agent=request, web_workflow=AsyncMock(), file_workflow=AsyncMock(),
                                 summary_agent=summary, read_skill=entry, skill_steps=SkillSteps(planner, reader, executor))
    return graph, executor, summary


@pytest.mark.asyncio
async def test_separate_permissions():
    """依次批准参考资料、执行和保存，旧问题不得复用，结果必须送入大纲模型。"""
    call = SkillCall(operation="bmi", arguments=["70", "175"])
    graph, executor, summary = build_graph(SkillPlan(resources=["references/FORMULAS.md"], calls=[call], save_report=True))
    state = await graph.run(thread_id="demo", question="计算 BMI 并保存")
    for expected in ("读取", "运行", "新建"):
        question = state["waiting_question"]
        assert question and expected in question["question"], state["message"]
        assert executor.execute.await_count == int(expected == "新建")
        executor.save.assert_not_called()
        state = await graph.answer(thread_id="demo", question_id=question["question_id"],
                                   answer="允许一次", permission_only=True)
        with pytest.raises(ValueError):
            await graph.answer(thread_id="demo", question_id=question["question_id"], answer="允许一次")
    assert state["status"] == "completed"
    executor.execute.assert_awaited_once_with(CALCULATOR, call)
    executor.save.assert_called_once()
    instructions = summary.prepare_skill_outline.await_args.args[1]
    assert "参考公式" in instructions and "BMI: 22.9" in instructions and "允许一次" not in instructions


@pytest.mark.asyncio
async def test_scope_and_denial():
    """后端每次只消费当前许可，长期授权由浏览器负责匹配和回复。"""
    call = SkillCall(operation="bmi", arguments=["70", "175"])
    graph, executor, _ = build_graph(SkillPlan(calls=[call, call, SkillCall(operation="1rm", arguments=["20", "3"])]))
    state = await graph.run(thread_id="first", question="计算")
    state = await graph.answer(thread_id="first", question_id=state["waiting_question"]["question_id"], answer="始终允许")
    assert executor.execute.await_count == 1 and "bmi" in state["waiting_question"]["question"]
    state = await graph.answer(thread_id="first", question_id=state["waiting_question"]["question_id"], answer="允许一次")
    assert executor.execute.await_count == 2 and "1rm" in state["waiting_question"]["question"]
    await graph.answer(thread_id="first", question_id=state["waiting_question"]["question_id"], answer="不允许")
    assert executor.execute.await_count == 2
    follow = await graph.run(thread_id="second", question="再算", previous_task_id="first")
    assert "bmi" in follow["waiting_question"]["question"] and executor.execute.await_count == 2
    fresh = await graph.run(thread_id="fresh", question="计算")
    assert "bmi" in fresh["waiting_question"]["question"] and executor.execute.await_count == 2


@pytest.mark.parametrize("skill,operation,args", [("other", "bmi", ["70", "175"]),
                                                (CALCULATOR, "shell", ["cmd"]), (CALCULATOR, "bmi", ["-c", "175"])])
def test_unregistered(skill, operation, args):
    """替换技能、操作编号或参数时，宿主必须在启动前拒绝。"""
    with pytest.raises(ValueError):
        check_call(skill, SkillCall(operation=operation, arguments=args))


@pytest.mark.asyncio
async def test_permission_sse():
    """模拟前端两次提交，验证 SSE 保持原编号、只接受匹配卡片且不公开内部授权表。"""
    import json
    from types import SimpleNamespace

    from api.chat.chat_stream import stream_chat
    from models.chat.chat_request import ChatSubmission

    graph, executor, _ = build_graph(SkillPlan(calls=[SkillCall(operation="bmi", arguments=["70", "175"])]))
    runtime = SimpleNamespace(show_thinking=False, get_conversation_workflow=AsyncMock(return_value=graph))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(material_agent_runtime=runtime)))

    async def submit(message, **fields):
        """将选项文字和编号送入真实事件生成器，取最后一帧的公开数据。"""
        frames = [frame async for frame in stream_chat(request, ChatSubmission(message=message, **fields))]
        return json.loads(frames[-1].split("data:", 1)[1])

    waiting = await submit("计算 BMI")
    assert waiting["waiting_question"]["is_skill_permission"] is True
    assert waiting["waiting_question"]["permission_scope"].endswith(":bmi")
    task = waiting["task_id"]
    fields = {"previous_task_id": task, "permission_id": waiting["waiting_question"]["question_id"]}
    assert (await submit("随便", **fields))["code"] == "invalid_permission"
    executor.execute.assert_not_awaited()
    done = await submit("允许一次", **fields)
    assert done["task_id"] == task and done["status"] == "completed" and "skill_grants" not in done
    assert (await submit("允许一次", **fields))["code"] == "invalid_permission"
    executor.execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_version_change_blocked(tmp_path):
    """在临时技能目录替换脚本，用未执行的替身确认审核摘要失配时不会启动进程。"""
    from integrations.skills.local_skill_executor import LocalSkillExecutor

    script = tmp_path / CALCULATOR / "scripts" / "body_calc.py"
    script.parent.mkdir(parents=True)
    script.write_text("print('changed')", encoding="utf-8")
    host = LocalSkillExecutor(tmp_path)
    host._run = AsyncMock()
    with pytest.raises(ValueError, match="未审核"):
        await host.execute(CALCULATOR, SkillCall(operation="bmi", arguments=["70", "175"]))
    host._run.assert_not_awaited()


@pytest.mark.asyncio
async def test_concurrent_answer():
    """模拟用户双击同一按钮，只有先到的请求能消费本次授权。"""
    import asyncio

    graph, executor, _ = build_graph(SkillPlan(calls=[SkillCall(operation="bmi", arguments=["70", "175"])]))
    waiting = await graph.run(thread_id="double", question="计算 BMI")
    answers = await asyncio.gather(*(graph.answer(thread_id="double", answer="允许一次",
                                   question_id=waiting["waiting_question"]["question_id"]) for _ in range(2)),
                                   return_exceptions=True)
    assert sum(isinstance(item, ValueError) for item in answers) == 1
    executor.execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_once_is_not_a_grant():
    """连续两次同类操作时，一次授权用完后必须重新询问，拒绝第二项不会撤销首次计算。"""
    call = SkillCall(operation="bmi", arguments=["70", "175"])
    graph, executor, _ = build_graph(SkillPlan(calls=[call, call]))
    first = await graph.run(thread_id="once", question="计算两次")
    second = await graph.answer(thread_id="once", question_id=first["waiting_question"]["question_id"], answer="允许一次")
    assert second["waiting_question"]["question_id"] != first["waiting_question"]["question_id"]
    await graph.answer(thread_id="once", question_id=second["waiting_question"]["question_id"], answer="不允许")
    executor.execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_request_permissions_avoid_interrupt_and_do_not_leak_to_next_turn():
    """本次允许 BMI 后直接完成两个计算，新一轮不传权限仍须询问。"""
    call = SkillCall(operation="bmi", arguments=["70", "175"])
    plan = SkillPlan(calls=[call, call])
    graph, executor, _ = build_graph(plan)
    scope, _ = _permission(CALCULATOR, plan)
    result = await graph.run(thread_id="allowed", question="计算",
                             skill_permissions={"full_access": False, "scopes": [scope]})
    assert result["status"] == "completed" and executor.execute.await_count == 2
    follow = await graph.run(thread_id="cleared", previous_task_id="allowed", question="再算")
    assert follow["status"] == "awaiting_user" and executor.execute.await_count == 2


@pytest.mark.asyncio
async def test_resume_uses_updated_permissions():
    """授权恢复时使用新快照，同类后续操作可继续，其他类型仍询问。"""
    call = SkillCall(operation="bmi", arguments=["70", "175"])
    plan = SkillPlan(calls=[call, call], save_report=True)
    graph, executor, _ = build_graph(plan)
    scope, _ = _permission(CALCULATOR, plan)
    waiting = await graph.run(thread_id="resume", question="计算并保存")
    resumed = await graph.answer(thread_id="resume", question_id=waiting["waiting_question"]["question_id"],
                                 answer="允许一次", skill_permissions={"full_access": False, "scopes": [scope]})
    assert executor.execute.await_count == 2
    assert resumed["status"] == "awaiting_user" and "新建" in resumed["waiting_question"]["question"]
    executor.save.assert_not_called()


@pytest.mark.asyncio
async def test_full_access_and_revocation_on_resume():
    """完全访问允许已登记的步骤；暂停期间撤销后，恢复后的其他步骤必须重新询问。"""
    call = SkillCall(operation="bmi", arguments=["70", "175"])
    plan = SkillPlan(resources=["references/FORMULAS.md"], calls=[call], save_report=True)
    graph, executor, _ = build_graph(plan)
    result = await graph.run(thread_id="full", question="计算", skill_permissions={"full_access": True, "scopes": []})
    assert result["status"] == "completed" and executor.execute.await_count == 1
    executor.save.assert_called_once()
    waiting = await graph.run(thread_id="revoked", question="计算")
    resumed = await graph.answer(thread_id="revoked", question_id=waiting["waiting_question"]["question_id"],
                                 answer="允许一次", skill_permissions={"full_access": False, "scopes": []})
    assert resumed["status"] == "awaiting_user" and "运行" in resumed["waiting_question"]["question"]


@pytest.mark.asyncio
async def test_sse_passes_request_permissions_to_workflow():
    """SSE 入口收到完全访问后，技能执行与结果在同一条请求中完成。"""
    import json
    from types import SimpleNamespace

    from api.chat.chat_stream import stream_chat
    from models.chat.chat_request import ChatSubmission

    graph, executor, _ = build_graph(SkillPlan(calls=[SkillCall(operation="bmi", arguments=["70", "175"])]))
    runtime = SimpleNamespace(show_thinking=False, get_conversation_workflow=AsyncMock(return_value=graph))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(material_agent_runtime=runtime)))
    submission = ChatSubmission(message="计算 BMI", skill_permissions={"full_access": True, "scopes": []})
    frames = [frame async for frame in stream_chat(request, submission)]
    final = json.loads(frames[-1].split("data:", 1)[1])
    assert final["status"] == "completed" and final["waiting_question"] is None
    executor.execute.assert_awaited_once()
