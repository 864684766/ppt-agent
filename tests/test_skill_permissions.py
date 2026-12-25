"""用真实 LangGraph 暂停和恢复，隔离模型、网络和子进程。"""

from unittest.mock import AsyncMock, Mock

import pytest

from domain.skills.skill_operations import CALCULATOR, check_call
from models.materials.material_summary import SkillOutlineCopy
from models.materials.request_analysis import RequestAnalysis, RequestAnalysisResult
from models.skills.skill_plan import SkillCall, SkillPlan
from workflows.materials.conversation_workflow.conversation_workflow import ConversationWorkflow
from workflows.materials.conversation_workflow.skill_steps import SkillSteps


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
    assert state["status"] == "completed" and not state["skill_grants"]
    executor.execute.assert_awaited_once_with(CALCULATOR, call)
    executor.save.assert_called_once()
    instructions = summary.prepare_skill_outline.await_args.args[1]
    assert "参考公式" in instructions and "BMI: 22.9" in instructions and "允许一次" not in instructions


@pytest.mark.asyncio
async def test_scope_and_denial():
    """同一操作继承授权，其他操作与新会话单独询问。拒绝后不继续执行。"""
    call = SkillCall(operation="bmi", arguments=["70", "175"])
    graph, executor, _ = build_graph(SkillPlan(calls=[call, call, SkillCall(operation="1rm", arguments=["20", "3"])]))
    state = await graph.run(thread_id="first", question="计算")
    state = await graph.answer(thread_id="first", question_id=state["waiting_question"]["question_id"], answer="始终允许")
    assert executor.execute.await_count == 2 and "1rm" in state["waiting_question"]["question"]
    await graph.answer(thread_id="first", question_id=state["waiting_question"]["question_id"], answer="不允许")
    assert executor.execute.await_count == 2
    follow = await graph.run(thread_id="second", question="再算", previous_task_id="first")
    assert "1rm" in follow["waiting_question"]["question"] and executor.execute.await_count == 4
    fresh = await graph.run(thread_id="fresh", question="计算")
    assert "bmi" in fresh["waiting_question"]["question"] and executor.execute.await_count == 4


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
