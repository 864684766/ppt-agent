"""在真实目录、读取工具与对话图之间注入模型替身，验证技能入口与后续决策。"""

import json
from unittest.mock import AsyncMock, Mock, call as recorded_call

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.utils.function_calling import convert_to_openai_tool

from agents.materials.skill_agent import SkillAgent

from agents.materials.request_analysis_agent import RequestAnalysisAgent
from config.settings import PROJECT_ROOT, Settings
from domain.skills.skill_reader_contract import SkillReadError
from integrations.skills.local_skill_catalog import LocalSkillCatalog
from integrations.skills.local_skill_reader import LocalSkillReader
from tools.skills.list_skills_tool import create_list_skills_tool
from tools.skills.read_skill_tool import create_read_skill_tool
from workflows.materials.conversation_workflow.conversation_workflow import ConversationWorkflow


def default_operations():
    """仅加载内置操作清单，不使用开发者本机 .env。"""
    return Settings(_env_file=PROJECT_ROOT / "config/skill_operations.env").skill_operations


def skill_call(name, arguments, identifier):
    """以指定调用编号模拟技能模型返回的工具请求。"""
    return AIMessage(content="", tool_calls=[{"name": name, "args": arguments, "id": identifier}])


def build_activation(tmp_path, calls):
    """用临时技能和预设工具请求组装主 Agent，返回模型、读取器的调用记录供断言。"""
    folder = tmp_path / "travel"
    folder.mkdir()
    (folder / "SKILL.md").write_text(
        "---\nname: guide\ndescription: 旅游规划\n---\n仅入口可见的内容 references/search.md", encoding="utf8")
    reader = Mock(wraps=LocalSkillReader(directory=tmp_path))
    model = Mock()
    model.bind_tools.return_value.ainvoke = AsyncMock(return_value=AIMessage(content="", tool_calls=calls))
    agent = RequestAnalysisAgent(model=model, prompt="判断请求",
        list_skills=create_list_skills_tool(catalog=LocalSkillCatalog(directory=tmp_path)),
        read_skill=create_read_skill_tool(reader=reader))
    return agent, model, reader


@pytest.mark.asyncio
@pytest.mark.parametrize("instructions", [
    "先读 scripts/query.py",
    "python ${SKILL_ROOT}/scripts/query.py",
    "按任务需要读取技能目录中的脚本。",
])
async def test_progressive_skill_decision(tmp_path, monkeypatch, instructions):
    """相对路径、根目录占位符和未逐字列出路径的说明均可按需读取同一技能内的脚本。"""
    call = {"id": "one", "name": "read_skill", "args": {"skill_id": "travel"}}
    agent, model, reader = build_activation(tmp_path, [call])
    folder = tmp_path / "travel"
    (folder / "references").mkdir()
    (folder / "scripts").mkdir()
    (folder / "references/search.md").write_text(instructions, encoding="utf8")
    (folder / "scripts/query.py").write_text("raise RuntimeError('只读源码')", encoding="utf8")

    async def decide(messages):
        """依据当轮真实工具返回给出下一项，检查入口交接与调用编号。"""
        last = messages[-1]
        content = json.loads(last.content)
        if not isinstance(last, ToolMessage):
            assert "安排旅行" in content["task"]["message"] and content["task"]["allow_web"] is False
            assert "skills" not in content["task"] and "仅入口可见的内容" in content["entry"]["content"]
            assert "scripts/query.py" not in last.content
            return skill_call("read_skill", {"skill_id": "travel", "resource_path": "references/search.md"}, "ref")
        if last.tool_call_id == "ref":
            assert content["content"] == instructions
            return skill_call("read_skill", {"skill_id": "travel", "resource_path": "scripts/query.py"}, "src")
        assert last.tool_call_id == "src" and "只读源码" in content["content"]
        return skill_call("SkillNextAction", {"operation": "script", "target": "scripts/query.py",
                                               "parameters": [{"label": "主题", "required": True,
                                                               "quote": "旅行", "tokens": ["内部参数占位"]}]}, "stop")

    skill_model = Mock()
    skill_model.bind_tools.return_value.ainvoke = AsyncMock(side_effect=decide)
    # 模型和审核只读一次配置，同时覆盖显示名称。
    monkeypatch.setenv("SKILL_OPERATIONS", '[{"name":"script","kind":"script","label":"测试操作名称"}]')
    skill_agent = SkillAgent(operations=Settings(_env_file=None).skill_operations, model=skill_model, prompt="决定下一步", read_skill=create_read_skill_tool(reader=reader))
    web, summary, files = AsyncMock(), AsyncMock(), AsyncMock()
    workflow = ConversationWorkflow(request_agent=agent, web_workflow=web,
                                    file_workflow=files, summary_agent=summary, skill_agent=skill_agent)
    state = await workflow.run(thread_id="trip", question="安排旅行", allow_web=False)
    assert [tool.name for tool in model.bind_tools.call_args.args[0]] == ["read_skill"]
    invoke = model.bind_tools.return_value.ainvoke
    invoke.assert_awaited_once()
    payload = json.loads(invoke.await_args.args[0][1][1])
    assert payload["skills"] == {"travel": {"name": "guide", "description": "旅游规划"}}
    assert reader.read.call_args_list == [recorded_call(skill_id="travel", resource_path=path)
        for path in ("SKILL.md", "references/search.md", "scripts/query.py")]
    assert skill_model.bind_tools.return_value.ainvoke.await_count == 3
    definitions = [convert_to_openai_tool(tool)["function"] for tool in skill_model.bind_tools.call_args.args[0]]
    assert [item["name"] for item in definitions] == ["read_skill", "SkillNextAction", "AskUserInput"]
    fields = definitions[1]["parameters"]["properties"]
    assert all(field["description"] for field in fields.values())
    # 验证模型实际收到的嵌套契约，保留数组约束并由当前技能决定传参方式。
    tokens = fields["parameters"]["items"]["properties"]["tokens"]
    assert tokens["type"] == "array" and tokens["items"]["type"] == "string"
    assert "当前已读技能" in tokens["description"] and "--format" not in tokens["description"]
    assert "内部参数占位" not in str(state) and "只读源码" not in str(state)
    assert "建议测试操作名称" in state["analysis"]["message"]
    # 名称覆盖只影响展示，脚本调用仍需单独审核。
    assert "测试操作名称" in state["waiting_question"]["question"]
    assert state["permission_scope"].startswith("script:skill:")
    assert state["analysis"]["status"] == "skill_decided" and state["analysis"]["plan"] is None
    assert state["status"] == "awaiting_user" and "scripts/query.py" in state["waiting_question"]["question"]
    assert "SKILL.md" in state["analysis"]["message"] and "仅入口可见的内容" not in str(state)
    web.run.assert_not_awaited()
    files.run.assert_not_awaited()
    summary.summarize.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("name, arguments, count", [
    ("read_skill", {"skill_id": "missing"}, 1),
    ("read_skill", {"skill_id": "travel", "resource_path": "references/search.md"}, 1),
    ("read_skill", {"skill_id": "travel"}, 2),
    ("unknown", {"skill_id": "travel"}, 1),
])
async def test_invalid_call_stops_before_read(tmp_path, name, arguments, count):
    """目录外编号、附属文件、多次请求或未知工具均应在首次读正文前中止。"""
    calls = [{"id": str(index), "name": name, "args": arguments} for index in range(count)]
    agent, model, reader = build_activation(tmp_path, calls)
    outcome = await agent.analyze(message="继续安排旅行", has_file=False, previous_points=("旧资料",))
    assert outcome.error_code == "invalid_plan" and outcome.plan is None
    reader.read.assert_not_called()
    model.bind_tools.return_value.ainvoke.assert_awaited_once()


@pytest.mark.asyncio
async def test_missing_entry_after_discovery(tmp_path):
    """模拟目录扫描后文件消失，不能把读取失败误报为已加载或再次调用模型。"""
    agent, model, reader = build_activation(tmp_path, [
        {"id": "one", "name": "read_skill", "args": {"skill_id": "travel"}}])
    # 仅让替身读取器报告入口失效，目录仍使用真实扫描结果。
    reader.read.side_effect = SkillReadError("技能入口失效")
    outcome = await agent.analyze(message="安排旅行", has_file=False)
    assert outcome.status == "failed" and outcome.error_code == "skill_read_failed"
    model.bind_tools.return_value.ainvoke.assert_awaited_once()

@pytest.mark.asyncio
@pytest.mark.parametrize("name, args", [
    ("read_skill", {"skill_id": "travel"}),
    ("read_skill", {"skill_id": "other", "resource_path": "references/search.md"}),
    ("read_skill", {"skill_id": "travel", "resource_path": "references/../outside.md"}),
    ("SkillNextAction", {"operation": "script", "target": "scripts/unknown.py"}),
    # 空结束和把未执行的操作当成结果都应阻止。
    ("SkillNextAction", {"operation": "finish"}),
    ("SkillNextAction", {"operation": "command", "target": "demo", "answer": "编造的结果"}),
    ("execute_command", {"command": "禁止直接运行"}),
])
async def test_skill_rejects_invalid_requests(tmp_path, name, args):
    """只让主 Agent 读取一次入口，拒绝重复入口、跨技能、越界路径及未注册操作。"""
    agent, _, reader = build_activation(tmp_path, [
        {"id": "one", "name": "read_skill", "args": {"skill_id": "travel"}}])
    activation = await agent.analyze(message="请读 references/unknown.md", has_file=False)
    model = Mock()
    model.bind_tools.return_value.ainvoke = AsyncMock(return_value=skill_call(name, args, "invalid"))
    skill = SkillAgent(operations=default_operations(), model=model, prompt="判断", read_skill=create_read_skill_tool(reader=reader))
    with pytest.raises(ValueError):
        await skill.decide(activation)
    reader.read.assert_called_once_with(skill_id="travel", resource_path="SKILL.md")


@pytest.mark.asyncio
async def test_finish_without_extra_reads(tmp_path):
    """入口已足够时，技能模型提交 finish，既不补读文件也不推测命令。"""
    agent, _, reader = build_activation(tmp_path, [
        {"id": "one", "name": "read_skill", "args": {"skill_id": "travel"}}])
    activation = await agent.analyze(message="继续整理旅行说明", has_file=True, previous_points=("旧资料",))
    assert activation.task["previous_point_samples"] == ["旧资料"] and activation.task["has_file"]
    model = Mock()
    model.bind_tools.return_value.ainvoke = AsyncMock(
        return_value=skill_call("SkillNextAction", {"operation": "finish", "answer": "按指南整理的内容"}, "done"))
    skill = SkillAgent(operations=default_operations(), model=model, prompt="判断", read_skill=create_read_skill_tool(reader=reader))
    paths, action = await skill.decide(activation)
    assert paths == ["SKILL.md"] and action.operation == "finish"
    model.bind_tools.return_value.ainvoke.assert_awaited_once()
    reader.read.assert_called_once_with(skill_id="travel", resource_path="SKILL.md")


@pytest.mark.asyncio
async def test_skill_failure_does_not_fall_back_to_web(tmp_path, caplog):
    """普通长文本不能充当技能决策。日志和图状态均不得回显模型正文或执行后续操作。"""
    agent, _, reader = build_activation(tmp_path, [
        {"id": "one", "name": "read_skill", "args": {"skill_id": "travel"}}])
    model = Mock()
    model.bind_tools.return_value.ainvoke = AsyncMock(return_value=AIMessage(content="未验证的航班占位"))
    skill = SkillAgent(operations=default_operations(), model=model, prompt="判断", read_skill=create_read_skill_tool(reader=reader))
    web = AsyncMock()
    workflow = ConversationWorkflow(request_agent=agent, web_workflow=web, file_workflow=AsyncMock(),
                                    summary_agent=AsyncMock(), skill_agent=skill)
    state = await workflow.run(thread_id="bad", question="安排旅行")
    assert state["status"] == "interrupted" and state["analysis"]["error_code"] == "skill_decision_failed"
    assert "skill_decision_failed" in caplog.text and "未验证的航班占位" not in caplog.text + str(state)
    web.run.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_size, budget", [(1, 0), (5, 0), (20, 2), (1, 2)])
async def test_resource_count_independent_of_model_calls(tmp_path, monkeypatch, batch_size, budget):
    """真实读取 20 个临时文件。每批只披露下一批路径，最后一轮单独提交决策。"""
    agent, main_model, reader = build_activation(tmp_path, [
        {"id": "entry", "name": "read_skill", "args": {"skill_id": "travel"}}])
    folder = tmp_path / "travel"
    (folder / "references").mkdir()
    paths = [f"references/part-{index}.md" for index in range(20)]
    batches = [paths[start:start + batch_size] for start in range(0, len(paths), batch_size)]
    (folder / "SKILL.md").write_text(
        "---\nname: guide\ndescription: 旅游规划\n---\n" + " ".join(batches[0]), encoding="utf8")
    for index, batch in enumerate(batches):
        # 只有本批最后一份文件列出下一批引用。其他文件不预先暴露后续路径。
        for path in batch:
            next_paths = batches[index + 1] if path == batch[-1] and index + 1 < len(batches) else []
            (folder / path).write_text(" ".join(next_paths), encoding="utf8")

    async def decide(messages):
        """仅根据入口或最后一条工具消息构造调用，绝不预知下一批路径。"""
        payload = json.loads(messages[-1].content)
        content = payload.get("entry", payload)["content"]
        if not content:
            return skill_call("SkillNextAction", {"operation": "finish", "answer": "按指南整理的内容"}, "done")
        return AIMessage(content="", tool_calls=[
            {"id": path, "name": "read_skill", "args": {"skill_id": "travel", "resource_path": path}}
            for path in content.splitlines()[-1].split()])

    monkeypatch.setenv("SKILL_MAX_MODEL_CALLS", str(budget))
    model = Mock()
    invoke = AsyncMock(side_effect=decide)
    model.bind_tools.return_value.ainvoke = invoke
    skill = SkillAgent(operations=default_operations(), model=model, prompt="按需读取", read_skill=create_read_skill_tool(reader=reader),
                       max_model_calls=Settings(_env_file=None).skill_max_model_calls)
    workflow = ConversationWorkflow(request_agent=agent, skill_agent=skill, web_workflow=AsyncMock(),
                                    file_workflow=AsyncMock(), summary_agent=AsyncMock())
    state = await workflow.run(thread_id="budget", question="按需读取旅行指南")
    main_model.bind_tools.return_value.ainvoke.assert_awaited_once()
    loaded = [item.kwargs["resource_path"] for item in reader.read.call_args_list]
    print("每批文件数", batch_size, "调用预算", budget, "实际模型调用", invoke.await_count, "已读附属文件", len(loaded) - 1)
    if budget and budget < len(batches) + 1:
        # 显式预算不够时停止，不伪造完成状态。
        assert state["analysis"]["error_code"] == "skill_call_limit"
        assert invoke.await_count == budget
        assert loaded == ["SKILL.md", *paths[:batch_size * budget]]
    else:
        assert state["status"] == "completed"
        assert state["message"] == "按指南整理的内容"
        assert invoke.await_count == len(batches) + 1
        assert loaded == ["SKILL.md", *paths]


@pytest.mark.asyncio
@pytest.mark.parametrize("via_chat", [True, False])
async def test_missing_skill_parameter_resumes_without_reread(tmp_path, via_chat):
    """缺必填时走普通追问，两种续答方式均复用技能并排除未经用户提供的条件。"""
    agent, main_model, reader = build_activation(tmp_path, [
        {"id": "entry", "name": "read_skill", "args": {"skill_id": "travel"}}])
    folder = tmp_path / "travel" / "references"
    folder.mkdir()
    reference = "--dest-name (required), --sort (optional), --check-in-date (optional)"
    (folder / "search.md").write_text(reference, encoding="utf8")
    command = {"operation": "command", "target": "travel", "subcommand": "search-hotel"}
    model = Mock()
    model.bind_tools.return_value.ainvoke = AsyncMock(side_effect=[
        skill_call("read_skill", {"skill_id": "travel", "resource_path": "references/search.md"}, "ref"),
        skill_call("SkillNextAction", {**command, "parameters": [
            {"label": "酒店目的地", "required": True}]}, "ask"),
        skill_call("SkillNextAction", {**command, "parameters": [
            {"label": "酒店目的地", "required": True, "quote": "九寨沟", "tokens": ["--dest-name", "九寨沟"]},
            {"label": "排序", "required": False, "quote": "按评分降序", "tokens": ["--sort", "rate_desc"]},
            {"label": "入住", "required": False, "quote": "明天", "tokens": ["--check-in-date", "2026-12-31"]},
            {"label": "景点", "required": False, "quote": "酒店目的地", "tokens": ["--poi-name", "景区"]},
        ]}, "stop"),
    ])
    skill = SkillAgent(operations=default_operations(), model=model, prompt="按需读取", read_skill=create_read_skill_tool(reader=reader))
    workflow = ConversationWorkflow(request_agent=agent, skill_agent=skill, web_workflow=AsyncMock(),
                                    file_workflow=AsyncMock(), summary_agent=AsyncMock())
    first = await workflow.run(thread_id="hotel", question="查酒店")
    assert first["status"] == "awaiting_user" and first["question_kind"] == "clarification"
    assert first["permission_scope"] is None and first["waiting_question"]["question"] == "请提供酒店目的地。"
    assert reference not in str(first)
    # 聊天框仅给目的地，图内恢复同时给出排序偏好。两者都不应出现日期和景区。
    answer = "九寨沟" if via_chat else "九寨沟，按评分降序"
    decisions = []
    decide = skill.decide

    async def capture(activation):
        """记录校验后的内部提议，确保敏感参数无需公开给客户端。"""
        paths, action = await decide(activation)
        decisions.append(action)
        return paths, action

    skill.decide = capture
    if via_chat:
        final = await workflow.run(thread_id="reply", question=answer, previous_task_id="hotel")
    else:
        final = await workflow.answer(thread_id="hotel", question_id=first["waiting_question"]["question_id"],
                                      answer=answer)
    assert final["analysis"]["status"] == "skill_decided" and final["skill_question_id"] is None
    assert decisions[0].arguments == ["search-hotel", "--dest-name", "九寨沟"] + (
        [] if via_chat else ["--sort", "rate_desc"])
    context = json.loads(model.bind_tools.return_value.ainvoke.await_args.args[0][1].content)
    assert context["references"] == {"references/search.md": reference}
    assert context["user_inputs"] == ["查酒店", answer]
    main_model.bind_tools.return_value.ainvoke.assert_awaited_once()
    assert reader.read.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("initial, current, expected", [(False, True, False), (True, None, None), (None, False, False)])
async def test_skill_network_constraint_after_clarification(tmp_path, initial, current, expected):
    """澄清续答保留原禁网要求，也接受新的禁网要求。普通网页许可不授予技能联网权限。"""
    agent, _, reader = build_activation(tmp_path, [
        {"id": "entry", "name": "read_skill", "args": {"skill_id": "travel"}}])
    api = {"operation": "api", "target": "https://example.org/trips"}
    model = Mock()
    invoke = AsyncMock(side_effect=[
        skill_call("SkillNextAction", {**api, "parameters": [{"label": "城市", "required": True}]}, "ask"),
        skill_call("SkillNextAction", {**api, "parameters": [
            {"label": "城市", "required": True, "quote": "东京", "tokens": ["东京"]}]}, "query"),
    ])
    model.bind_tools.return_value.ainvoke = invoke
    skill = SkillAgent(operations=default_operations(), model=model, prompt="依据说明决策", read_skill=create_read_skill_tool(reader=reader))
    graph = ConversationWorkflow(request_agent=agent, skill_agent=skill, web_workflow=AsyncMock(),
                                 file_workflow=AsyncMock(), summary_agent=AsyncMock())
    await graph.run(thread_id="ask", question="查行程", allow_web=initial)
    reply = await graph.run(thread_id="answer", question="东京", previous_task_id="ask", allow_web=current)
    context = json.loads(invoke.await_args.args[0][1].content)
    assert context["task"]["allow_web"] is expected and reply["allow_web"] is expected
    if expected is False:
        assert reply["status"] == "interrupted" and "禁止联网" in reply["message"]
    else:
        assert reply["status"] == "awaiting_user" and reply["permission_scope"].startswith("network:skill:")


@pytest.mark.asyncio
async def test_configured_operations_control_model_and_review(tmp_path, monkeypatch):
    """系统清单整体替换默认值，新增文件操作可审核，删除的命令在两个入口都被拒绝。"""
    from models.skills.skill_decision import SkillNextAction

    monkeypatch.setenv("SKILL_OPERATIONS", '[{"name":"archive","kind":"file","label":"归档文件"}]')
    agent, _, reader = build_activation(tmp_path, [
        {"id": "entry", "name": "read_skill", "args": {"skill_id": "travel"}}])
    model = Mock()
    invoke = AsyncMock(side_effect=[
        skill_call("SkillNextAction", {"operation": "archive", "target": "E:/reports/a.txt"}, "archive"),
        skill_call("SkillNextAction", {"operation": "command", "target": "removed"}, "removed"),
    ])
    model.bind_tools.return_value.ainvoke = invoke
    skill = SkillAgent(operations=default_operations(), model=model, prompt="按说明操作",
                       read_skill=create_read_skill_tool(reader=reader))
    definition = convert_to_openai_tool(model.bind_tools.call_args.args[0][1])["function"]
    assert definition["parameters"]["properties"]["operation"]["enum"] == ["archive", "finish"]
    graph = ConversationWorkflow(request_agent=agent, skill_agent=skill, web_workflow=AsyncMock(),
                                 file_workflow=AsyncMock(), summary_agent=AsyncMock())
    waiting = await graph.run(thread_id="archive", question="归档文件")
    assert waiting["permission_scope"] == "file:archive:E:/reports/a.txt"
    assert "归档文件" in waiting["waiting_question"]["question"]
    removed = await graph.run(thread_id="removed", question="调用命令")
    assert removed["analysis"]["error_code"] == "skill_decision_failed"
    # 即使适配器直接提交已删除操作，完全访问也不能重新启用它。
    blocked = graph._skill_review.start({**waiting, "access_permissions": {"full_access": True}},
        "travel", SkillNextAction(operation="command", target="removed"))
    assert blocked["status"] == "interrupted" and "未启用" in blocked["message"]


def test_empty_and_invalid_operations(monkeypatch):
    """空清单只允许结束。拒绝重名、保留字及没有实现的审核方式。"""
    from pydantic import ValidationError
    from models.skills.skill_decision import build_action_model

    monkeypatch.setenv("SKILL_OPERATIONS", "[]")
    model = build_action_model(default_operations())
    assert model(operation="finish", answer="整理完成的正文").operation == "finish"
    with pytest.raises(ValidationError):
        model(operation="script", target="scripts/demo.py")
    rule = {"name": "download", "label": "下载", "kind": "network"}
    for rules in ([rule, rule], [{**rule, "name": "finish"}], [{**rule, "kind": "unknown"}]):
        monkeypatch.setenv("SKILL_OPERATIONS", json.dumps(rules))
        with pytest.raises(ValidationError):
            default_operations()


@pytest.mark.asyncio
@pytest.mark.parametrize("via_chat", [True, False])
async def test_skill_question_then_direct_answer(tmp_path, via_chat):
    """模拟任意技能先确认用户偏好再交付正文，两条续答路径都不重复匹配或发起授权。"""
    agent, main, reader = build_activation(tmp_path, [
        {"id": "entry", "name": "read_skill", "args": {"skill_id": "travel"}}])
    folder = tmp_path / "travel" / "references"
    folder.mkdir()
    (folder / "search.md").write_text("先确认出行偏好，按用户选择给出安排。", encoding="utf8")
    question = {"question": "更喜欢哪种出行方式？", "reason": "用于安排路线。", "options": ["步行", "骑车"]}
    answer = "上午沿河步行，下午在公园休息。"
    model = Mock()
    invoke = AsyncMock(side_effect=[
        skill_call("read_skill", {"skill_id": "travel", "resource_path": "references/search.md"}, "ref"),
        skill_call("AskUserInput", question, "ask"),
        skill_call("SkillNextAction", {"operation": "finish", "answer": answer}, "done"),
    ])
    model.bind_tools.return_value.ainvoke = invoke
    skill = SkillAgent(model=model, operations=(), prompt="按指引行动", read_skill=create_read_skill_tool(reader=reader))
    schema = convert_to_openai_tool(model.bind_tools.call_args.args[0][2])
    print(json.dumps(schema, ensure_ascii=False), question)
    assert all(field["description"] for field in schema["function"]["parameters"]["properties"].values())
    graph = ConversationWorkflow(request_agent=agent, skill_agent=skill, web_workflow=AsyncMock(),
                                 file_workflow=AsyncMock(), summary_agent=AsyncMock())
    waiting = await graph.run(thread_id="trip", question="安排一天行程")
    card = waiting["waiting_question"]
    print(card)
    assert invoke.await_count == 2 and waiting["status"] == "awaiting_user"
    assert waiting["permission_scope"] is None and card["allow_free_text"]
    assert all(card[key] == value for key, value in question.items())
    if via_chat:
        done = await graph.run(thread_id="follow", previous_task_id="trip", question="步行")
    else:
        done = await graph.answer(thread_id="trip", question_id=card["question_id"], answer="步行")
    context = json.loads(invoke.await_args.args[0][1].content)
    assert context["user_inputs"] == ["安排一天行程", "步行"] and "references/search.md" in context["references"]
    assert done["status"] == "completed" and done["message"] == answer and not done["waiting_question"]
    assert done["analysis"]["plan"]["reply"] == answer and reader.read.call_count == 2
    main.bind_tools.return_value.ainvoke.assert_awaited_once()


def build_search_graph(tmp_path, replies, *, budget=0):
    """通过真实搜索工具和图验证授权分派，默认只替换供应商及模型。"""
    from tools.web.search_web_tool import create_search_web_tool
    from models.web.web_search_candidate import WebSearchCandidate

    agent, main, reader = build_activation(tmp_path, [
        {"id": "entry", "name": "read_skill", "args": {"skill_id": "travel"}}])
    client = AsyncMock()
    client.search.return_value = (WebSearchCandidate(
        candidate_id="one", title="公开资料", url="https://example.org/source", snippet="仅供模型读取的摘要"),)
    model = Mock()
    invoke = AsyncMock(side_effect=replies)
    model.bind_tools.return_value.ainvoke = invoke
    skill = SkillAgent(model=model, prompt="按说明检索", read_skill=create_read_skill_tool(reader=reader),
                       operations=default_operations(), search_tool=create_search_web_tool(client=client),
                       search_endpoint="https://search.example.org/query", max_model_calls=budget)
    # 真实工具使用原参数契约，不能通过提议枚举绕开参数校验。
    definitions = [convert_to_openai_tool(item)["function"] for item in model.bind_tools.call_args.args[0]]
    assert definitions[-1]["name"] == "search_web"
    assert "query" in definitions[-1]["parameters"]["properties"]
    assert "search_web" not in definitions[1]["parameters"]["properties"]["operation"]["enum"]
    graph = ConversationWorkflow(request_agent=agent, skill_agent=skill, web_workflow=AsyncMock(),
                                 file_workflow=AsyncMock(), summary_agent=AsyncMock())
    return graph, main, reader, invoke, client


@pytest.mark.asyncio
async def test_search_authorization_and_feedback(tmp_path):
    """先读参考再发起两次不同查询，每次批准只执行一次，消息编号与真实结果一一配对。"""
    graph, main, reader, invoke, client = build_search_graph(tmp_path, [
        skill_call("read_skill", {"skill_id": "travel", "resource_path": "references/search.md"}, "ref"),
        skill_call("search_web", {"query": "公开资料一", "max_results": 1}, "first"),
        skill_call("search_web", {"query": "公开资料二"}, "second"),
        skill_call("SkillNextAction", {"operation": "finish", "answer": "整理完成"}, "done"),
    ])
    folder = tmp_path / "travel" / "references"
    folder.mkdir()
    (folder / "search.md").write_text("分两次检索公开资料", encoding="utf8")
    state = await graph.run(thread_id="queries", question="根据说明查找资料")
    for index in range(2):
        card = state["waiting_question"]
        assert state["status"] == "awaiting_user" and "search.example.org" in card["question"]
        assert state["permission_scope"].startswith("search:skill:")
        assert client.search.await_count == index and invoke.await_count == index + 2
        assert "仅供模型读取的摘要" not in str(state) and "公开资料一" not in str(state)
        state = await graph.answer(thread_id="queries", question_id=card["question_id"],
                                   answer="允许一次", permission_only=True)
        with pytest.raises(ValueError):
            await graph.answer(thread_id="queries", question_id=card["question_id"], answer="允许一次")
    assert state["message"] == "整理完成" and state["permission_scope"] is None
    assert [item.kwargs["query"] for item in client.search.await_args_list] == ["公开资料一", "公开资料二"]
    messages = invoke.await_args.args[0]
    assert json.loads(messages[1].content)["references"] == {"references/search.md": "分两次检索公开资料"}
    assert [m.tool_call_id for m in messages if isinstance(m, ToolMessage)] == ["first", "second"]
    assert json.loads(messages[-1].content)["items"][0]["snippet"] == "仅供模型读取的摘要"
    main.bind_tools.return_value.ainvoke.assert_awaited_once()
    assert reader.read.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["denied", "forbidden", "budget", "invalid"])
async def test_search_not_dispatched(tmp_path, mode):
    """拒绝、禁网、预算不够、无效参数均不得发请求。"""
    graph, _, _, invoke, client = build_search_graph(tmp_path, [
        skill_call("search_web", {"query": "" if mode == "invalid" else "公开检索"}, "one"),
    ], budget=1 if mode == "budget" else 0)
    state = await graph.run(thread_id="stop", question="查资料", allow_web=False if mode == "forbidden" else None,
                            access_permissions={"full_access": mode != "denied"})
    if mode == "denied":
        state = await graph.answer(thread_id="stop", question_id=state["waiting_question"]["question_id"],
                                   answer="不允许")
        assert "拒绝" in state["message"]
    else:
        assert state["status"] == "interrupted"
    client.search.assert_not_awaited()
    invoke.assert_awaited_once()


@pytest.mark.asyncio
async def test_search_failure_then_ask(tmp_path, caplog):
    """真实工具异常只回传安全错误，普通续答不重复执行。"""
    from domain.web.web_search_contract import WebSearchError

    graph, _, _, invoke, client = build_search_graph(tmp_path, [
        skill_call("search_web", {"query": "公开检索"}, "one"),
        skill_call("AskUserInput", {"question": "能否提供资料？", "reason": "检索失败。"}, "ask"),
        skill_call("SkillNextAction", {"operation": "finish", "answer": "依据补充资料整理"}, "finish"),
    ])
    client.search.side_effect = WebSearchError("不应泄露的异常文本")
    state = await graph.run(thread_id="failed", question="查资料", access_permissions={"full_access": True})
    assert state["status"] == "awaiting_user" and state["permission_scope"] is None
    reply = invoke.await_args.args[0][-1]
    assert reply.status == "error" and "不应泄露" not in reply.content + caplog.text
    done = await graph.run(thread_id="continue", question="改用我的资料", previous_task_id="failed")
    assert done["message"] == "依据补充资料整理"
    assert invoke.await_args.args[0][-1].status == "error"
    client.search.assert_awaited_once()


@pytest.mark.asyncio
async def test_duplicate_skill_search_does_not_repeat(tmp_path):
    """模型换编号再次提交相同参数时，已有授权也不能造成重复请求。"""
    graph, _, _, _, client = build_search_graph(tmp_path, [
        skill_call("search_web", {"query": "同一主题"}, "a"),
        skill_call("search_web", {"query": "同一主题", "max_results": 5}, "b"),
    ])
    done = await graph.run(thread_id="duplicate", question="查资料", access_permissions={"full_access": True})
    assert done["status"] == "interrupted" and done["analysis"]["error_code"] == "skill_decision_failed"
    client.search.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancelled_skill_search(tmp_path, caplog):
    """取消搜索时保留取消日志及上级关联，不把取消当作返回结果送回模型。"""
    import asyncio

    caplog.set_level("INFO")
    graph, _, _, invoke, client = build_search_graph(tmp_path, [
        skill_call("search_web", {"query": "不得记录的关键词"}, "cancel"),
    ])
    started = asyncio.Event()

    async def slow_search(**kwargs):
        """模拟已发出但尚未返回的请求，由外层取消整轮任务。"""
        started.set()
        await asyncio.Event().wait()

    client.search.side_effect = slow_search
    task = asyncio.create_task(graph.run(thread_id="cancel", question="查资料", access_permissions={"full_access": True}))
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    invoke.assert_awaited_once()
    assert "event=cancelled operation=agent.SkillAgent.execute_approved" in caplog.text
    assert "parent_operation_id=" in caplog.text and "不得记录的关键词" not in caplog.text
