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
    assert "answer" not in fields and "target" in definitions[1]["parameters"]["required"]
    assert all(field["description"] for field in fields.values())
    # 验证模型实际收到的嵌套契约，保留数组约束并由当前技能决定传参方式。
    tokens = fields["parameters"]["items"]["properties"]["tokens"]
    assert tokens["type"] == "array" and tokens["items"]["type"] == "string"
    assert "当前已读技能" in tokens["description"] and "--format" not in tokens["description"]
    assert "内部参数占位" not in str(state) and "只读源码" not in str(state)
    assert "建议测试操作名称" in state["analysis"]["message"]
    # 名称覆盖只影响展示，脚本调用仍需单独审核。
    assert "测试操作名称" in state["waiting_question"]["question"]
    assert state["permission_scope"] == "tool:script"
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
async def test_direct_answer_without_extra_reads(tmp_path):
    """入口已足够时，技能模型直接返回正文，既不补读文件也不推测命令。"""
    agent, _, reader = build_activation(tmp_path, [
        {"id": "one", "name": "read_skill", "args": {"skill_id": "travel"}}])
    activation = await agent.analyze(message="继续整理旅行说明", has_file=True, previous_points=("旧资料",))
    assert activation.task["previous_point_samples"] == ["旧资料"] and activation.task["has_file"]
    model = Mock()
    model.bind_tools.return_value.ainvoke = AsyncMock(
        return_value=AIMessage(content="按指南整理的内容"))
    skill = SkillAgent(operations=default_operations(), model=model, prompt="判断", read_skill=create_read_skill_tool(reader=reader))
    paths, action = await skill.decide(activation)
    assert paths == ["SKILL.md"] and action == "按指南整理的内容"
    model.bind_tools.return_value.ainvoke.assert_awaited_once()
    reader.read.assert_called_once_with(skill_id="travel", resource_path="SKILL.md")


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [
    AIMessage(content="   "),
    AIMessage(content="未验证的航班占位", invalid_tool_calls=[{"name": "read_skill", "args": "{", "id": "bad"}]),
])
async def test_skill_failure_does_not_fall_back_to_web(tmp_path, caplog, reply):
    """空正文和无效工具调用均不能当作最终答案。日志和图状态均不得回显模型正文或执行后续操作。"""
    agent, _, reader = build_activation(tmp_path, [
        {"id": "one", "name": "read_skill", "args": {"skill_id": "travel"}}])
    model = Mock()
    model.bind_tools.return_value.ainvoke = AsyncMock(return_value=reply)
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
            return AIMessage(content="按指南整理的内容")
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
        assert reply["status"] == "awaiting_user" and reply["permission_scope"] == "tool:api"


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
    assert definition["parameters"]["properties"]["operation"]["const"] == "archive"
    graph = ConversationWorkflow(request_agent=agent, skill_agent=skill, web_workflow=AsyncMock(),
                                 file_workflow=AsyncMock(), summary_agent=AsyncMock())
    waiting = await graph.run(thread_id="archive", question="归档文件")
    assert waiting["permission_scope"] == "tool:archive"
    assert "归档文件" in waiting["waiting_question"]["question"]
    removed = await graph.run(thread_id="removed", question="调用命令")
    assert removed["analysis"]["error_code"] == "skill_decision_failed"
    # 即使适配器直接提交已删除操作，完全访问也不能重新启用它。
    blocked = graph._skill_review.start({**waiting, "access_permissions": {"full_access": True}},
        SkillNextAction(operation="command", target="removed"))
    assert blocked["status"] == "interrupted" and "未启用" in blocked["message"]


def test_empty_and_invalid_operations(monkeypatch):
    """空清单不注册外部操作提议。拒绝重名、保留字及没有实现的审核方式。"""
    from pydantic import ValidationError
    from models.skills.skill_decision import build_action_model

    monkeypatch.setenv("SKILL_OPERATIONS", "[]")
    assert build_action_model(default_operations()) is None
    rule = {"name": "download", "label": "下载", "kind": "network"}
    for rules in ([rule, rule], [{**rule, "name": "read_skill"}], [{**rule, "kind": "unknown"}]):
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
        AIMessage(content=answer),
    ])
    model.bind_tools.return_value.ainvoke = invoke
    skill = SkillAgent(model=model, operations=(), prompt="按指引行动", read_skill=create_read_skill_tool(reader=reader))
    schema = convert_to_openai_tool(model.bind_tools.call_args.args[0][1])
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


def build_search_graph(tmp_path, replies, *, budget=0, api_get=None):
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
                       search_endpoint="https://search.example.org/query", max_model_calls=budget, api_get=api_get)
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
        # 同轮有文字和有效工具调用时，优先处理工具，不能提前把说明当答案。
        AIMessage(content="还需检索", tool_calls=[{"name": "search_web", "args": {"query": "公开资料二"}, "id": "second"}]),
        AIMessage(content=[{"type": "text", "text": "整理完成"}]),
    ])
    folder = tmp_path / "travel" / "references"
    folder.mkdir()
    (folder / "search.md").write_text("分两次检索公开资料", encoding="utf8")
    state = await graph.run(thread_id="queries", question="根据说明查找资料")
    for index in range(2):
        card = state["waiting_question"]
        assert state["status"] == "awaiting_user" and "search.example.org" in card["question"]
        assert state["permission_scope"] == "tool:search_web"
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
        AIMessage(content="依据补充资料整理"),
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


def build_cli_graph(tmp_path, instructions, replies):
    """使用临时技能和模型替身，保留真实读取、依赖决策、审批与恢复，进程由用例替换。"""
    from integrations.skills.local_command import LocalCommandRunner

    agent, main, reader = build_activation(tmp_path, [
        {"id": "entry", "name": "read_skill", "args": {"skill_id": "travel"}}])
    entry = tmp_path / "travel" / "SKILL.md"
    entry.write_text("---\nname: demo\ndescription: 测试通用工具\n---\n" + instructions, encoding="utf8")
    model = Mock()
    invoke = AsyncMock(side_effect=replies)
    model.bind_tools.return_value.ainvoke = invoke
    skill = SkillAgent(model=model, prompt="依据说明执行", read_skill=create_read_skill_tool(reader=reader),
                       operations=default_operations(), command_runner=LocalCommandRunner("api", skills_root=tmp_path))
    fields = convert_to_openai_tool(model.bind_tools.call_args.args[0][1])["function"]["parameters"]["properties"]
    assert fields["install_command"]["description"] and "key_env" not in fields and "key_required" not in fields
    graph = ConversationWorkflow(request_agent=agent, skill_agent=skill, web_workflow=AsyncMock(),
                                 file_workflow=AsyncMock(), summary_agent=AsyncMock())
    return graph, invoke, reader


@pytest.mark.asyncio
@pytest.mark.parametrize("program,install", [("weather", "npm i -g @sample/weather-cli"),
                                           ("books", "uv tool install book-index")])
async def test_cli_missing_install_resume(tmp_path, monkeypatch, program, install):
    """不同程序与包名均依据原文安装，安装联网许可不能沿用到查询，已读文档不重复加载。"""
    from integrations.skills import local_process
    command = {"operation": "command", "target": program, "subcommand": "lookup",
               "parameters": [{"label": "城市", "required": True, "quote": "杭州", "tokens": ["杭州"]}]}
    graph, invoke, reader = build_cli_graph(tmp_path, f"{program} lookup，安装 `{install}`", [
        skill_call("SkillNextAction", command, "probe"),
        skill_call("SkillNextAction", {**command, "install_command": install}, "run"),
        AIMessage(content="有两条记录"),
    ])
    run = AsyncMock(side_effect=[(0, "", False), (0, "两条记录", False)])
    monkeypatch.setattr(local_process, "run_process", run)
    monkeypatch.setattr(local_process, "find_program", lambda name: "" if name == program and not run.await_count else name)
    state = await graph.run(thread_id="cli", question="查杭州", access_permissions={"full_access": True})
    for index in range(2):
        assert state["status"] == "awaiting_user", state["message"]
        assert state["permission_scope"] == "tool:command"
        card = state["waiting_question"]
        assert "联网" in card["question"] and card["options"] == ["允许一次", "始终允许", "不允许"]
        assert invoke.await_count == 2 and run.await_count == index
        state = await graph.answer(thread_id="cli", question_id=card["question_id"],
                                   answer="允许一次", permission_only=True)
    assert state["message"] == "有两条记录" and reader.read.call_count == 1
    assert run.await_args.args[0].argv == ("lookup", "杭州")
    messages = invoke.await_args.args[0]
    assert "两条记录" in messages[-1].content
    assert [m.tool_call_id for m in messages if isinstance(m, ToolMessage)] == ["probe", "run"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["normal", "denied", "forbidden", "auth", "verify"])
async def test_cli_failure_and_trial(tmp_path, monkeypatch, mode):
    """拒绝、禁网不执行。认证失败和安装验证失败均返回明确提示。"""
    from integrations.skills import local_process

    command = {"operation": "command", "target": "demo"}
    if mode == "verify":
        command["install_command"] = "npm i -g demo"
    graph, invoke, _ = build_cli_graph(tmp_path, "demo 安装 `npm i -g demo`", [
        skill_call("SkillNextAction", command, "attempt"),
        AIMessage(content="试用成功")])
    run = AsyncMock(return_value=(0, "结果", mode == "auth"))
    monkeypatch.setattr(local_process, "run_process", run)
    monkeypatch.setattr(local_process, "find_program", lambda name: "" if mode == "verify" and name == "demo" else name)
    state = await graph.run(thread_id="cli", question="按技能执行", allow_web=False if mode == "forbidden" else None)
    for index in range(2):
        if not state["waiting_question"]:
            break
        state = await graph.answer(thread_id="cli", question_id=state["waiting_question"]["question_id"],
                                   answer="不允许" if mode == "denied" else "允许一次", permission_only=True)
    expected = {"normal": "试用成功", "denied": "已拒绝",
                "forbidden": "禁止联网", "auth": "认证失败", "verify": "仍找不到"}
    assert expected[mode] in state["message"]
    assert run.await_count == int(mode in {"normal", "auth", "verify"})
    assert invoke.await_count == (2 if mode == "normal" else 1)


@pytest.mark.asyncio
async def test_cli_no_install_instructions(tmp_path, monkeypatch):
    """无安装说明时返回缺失事实，由模型普通追问，不产生授权卡片或进程。"""
    from integrations.skills import local_process

    graph, invoke, reader = build_cli_graph(tmp_path, "请用 indexer 查询", [
        skill_call("SkillNextAction", {"operation": "command", "target": "indexer"}, "missing"),
        skill_call("AskUserInput", {"question": "缺少 indexer，如何继续？", "reason": "未找到安装说明。"}, "ask")])
    monkeypatch.setattr(local_process, "find_program", lambda name: "")
    run = AsyncMock()
    monkeypatch.setattr(local_process, "run_process", run)
    state = await graph.run(thread_id="missing", question="查索引")
    assert state["status"] == "awaiting_user" and state["permission_scope"] is None
    assert "找不到 indexer" in invoke.await_args.args[0][-1].content and reader.read.call_count == 1
    run.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("extension", ["py", "js"])
async def test_relative_script_approval(tmp_path, monkeypatch, changed, extension):
    """合并授权卡只展示相对脚本路径，执行时核对原目录、解释器和授权期间的源码变化。"""
    import sys
    from integrations.skills import local_process

    # 模拟部署环境中的 Node.js，测试不依赖系统安装。
    node = str(tmp_path / "node")
    monkeypatch.setattr(local_process, "find_program", lambda name: node if name == "node" else "")
    path = f"scripts/read_report.{extension}"
    graph, invoke, _ = build_cli_graph(tmp_path, "按说明读取并执行 " + path, [
        skill_call("read_skill", {"skill_id": "travel", "resource_path": path}, "src"),
        skill_call("SkillNextAction", {"operation": "script", "target": path}, "run"),
        AIMessage(content="已读取报告")])
    script = tmp_path / "travel" / path
    script.parent.mkdir()
    script.write_text("print(1)" if extension == "py" else "console.log(1)", encoding="utf8")
    run = AsyncMock(return_value=(0, "1", False))
    monkeypatch.setattr(local_process, "run_process", run)
    state = await graph.run(thread_id="report", question="读取报告")
    card = state["waiting_question"]
    assert state["permission_scope"] == "tool:script" and "联网" in card["question"]
    assert path in card["question"] and "python" not in card["question"].lower()
    assert str(tmp_path) not in card["question"] and "[" not in card["question"]
    if changed:
        script.write_text("print(2)", encoding="utf8")
    state = await graph.answer(thread_id="report", question_id=card["question_id"],
                               answer="允许一次", permission_only=True)
    if changed:
        assert "已变化" in state["message"]
        run.assert_not_awaited()
    else:
        stage = run.await_args.args[0]
        assert stage.script_root == str(tmp_path / "travel")
        assert stage.program == (sys.executable if extension == "py" else node)
        # 审批恢复后只带当前执行器的专属配置，Node.js 不应收到 Python 环境变量。
        expected_env = {"PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"} if extension == "py" else {}
        assert dict(stage.environment) == expected_env
        assert stage.argv == (path,) and state["message"] == "已读取报告"
        assert invoke.await_args.args[0][-1].content == "1"


@pytest.mark.asyncio
async def test_missing_node_stops_script(tmp_path, monkeypatch):
    """技能指定 JS 但环境缺少 Node.js 时，返回可操作的提示，不启动子进程。"""
    from integrations.skills import local_process

    path = "scripts/report.js"
    graph, _, _ = build_cli_graph(tmp_path, "运行 " + path, [
        skill_call("read_skill", {"skill_id": "travel", "resource_path": path}, "src"),
        skill_call("SkillNextAction", {"operation": "script", "target": path}, "run")])
    script = tmp_path / "travel" / path
    script.parent.mkdir()
    script.write_text("console.log(1)", encoding="utf8")
    monkeypatch.setattr(local_process, "find_program", lambda name: "")
    run = AsyncMock()
    monkeypatch.setattr(local_process, "run_process", run)
    state = await graph.run(thread_id="missing-node", question="读取报告")
    assert "未找到 Node.js" in state["message"]
    run.assert_not_awaited()


@pytest.mark.asyncio
async def test_cli_repair_reuses_reference_and_reviews_new_arguments(tmp_path, monkeypatch):
    """遗漏选项时回传解析错误，复用已读资料；单次授权不能沿用，长期授权按工具复用。"""
    from integrations.skills import local_process
    from domain.skills.skill_command import SkillArgumentError

    def lookup(tokens, identifier):
        """构造同一用户条件的不同命令参数，模拟模型自检前后。"""
        return skill_call("SkillNextAction", {"operation": "command", "target": "catalog", "subcommand": "lookup",
            "parameters": [{"label": "地区", "required": True, "quote": "西安", "tokens": tokens}]}, identifier)

    ref = skill_call("read_skill", {"skill_id": "travel", "resource_path": "references/query.md"}, "ref")
    fixed = lookup(["--region", "西安"], "fixed")
    done = AIMessage(content="完成")
    graph, invoke, reader = build_cli_graph(tmp_path, "catalog 查询前阅读 references/query.md", [
        ref, lookup(["西安"], "bad"), fixed, done, ref, fixed, done])
    folder = tmp_path / "travel" / "references"
    folder.mkdir()
    (folder / "query.md").write_text("catalog lookup 必须传入 --region 地区", encoding="utf8")
    run = AsyncMock(side_effect=[SkillArgumentError("缺少必填选项 --region"), (0, "一条", False), (0, "一条", False)])
    monkeypatch.setattr(local_process, "run_process", run)
    monkeypatch.setattr(local_process, "find_program", lambda name: name)
    first = await graph.run(thread_id="repair", question="查询西安")
    second = await graph.answer(thread_id="repair", question_id=first["waiting_question"]["question_id"],
                                answer="允许一次", permission_only=True)
    assert run.await_count == 1 and reader.read.call_count == 2
    assert "--region" in second["waiting_question"]["question"]
    assert first["permission_scope"] == second["permission_scope"] == "tool:command"
    feedback = invoke.await_args.args[0][-1]
    assert feedback.tool_call_id == "bad" and feedback.status == "error" and "--region" in feedback.content
    saved = {"scopes": [second["permission_scope"]]}
    result = await graph.answer(thread_id="repair", question_id=second["waiting_question"]["question_id"],
                                answer="始终允许", permission_only=True, access_permissions=saved)
    assert result["message"] == "完成" and run.await_count == 2
    again = await graph.run(thread_id="remembered", question="查询西安", access_permissions=saved)
    assert again["message"] == "完成" and run.await_count == 3


def api_request(identifier, category):
    """按同一个用户目标构造相互独立的接口查询，参数只在后端保存。"""
    return {"id": identifier, "name": "SkillNextAction", "args": {
        "operation": "api", "target": "https://example.org/exercises/",
        "parameters": [{"label": "类别", "required": True, "quote": "增肌",
                        "tokens": [f"?category={category}&format=json"]}]}}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["success", "deny_second", "duplicate_id", "failed_first", "mixed"])
async def test_skill_batch_resume(tmp_path, mode):
    """一条模型消息的多项调用逐项授权。拒绝不继续，成功或查询失败均按原编号一次回传。"""
    calls = [api_request("one", 11), api_request("one" if mode == "duplicate_id" else "two", 12)]
    if mode == "mixed":
        calls.insert(1, {"id": "search", "name": "search_web", "args": {"query": "运动"}})
        calls.append({"id": "read", "name": "read_skill", "args": {
            "skill_id": "travel", "resource_path": "references/extra.md"}})
    api = AsyncMock(side_effect=[RuntimeError("private-error") if mode == "failed_first" else {"count": 1},
                                 {"count": 2}])
    graph, main, reader, invoke, search = build_search_graph(tmp_path, [
        AIMessage(content="", tool_calls=calls), AIMessage(content="训练建议")], api_get=api)
    if mode == "mixed":
        folder = tmp_path / "travel" / "references"
        folder.mkdir()
        (folder / "extra.md").write_text("补充说明", encoding="utf8")
    state = await graph.run(thread_id="batch", question="增肌")
    if mode == "duplicate_id":
        assert state["status"] == "interrupted" and not api.await_count
        return
    # 同一域名的持久范围相同，允许一次仍要逐个确认。
    questions = set()
    for index, call in enumerate(calls):
        if call["name"] == "read_skill":
            continue
        assert invoke.await_count == 1 and api.await_count + search.search.await_count == index
        assert state["status"] == "awaiting_user" and state["waiting_question"]["question_id"] not in questions
        questions.add(state["waiting_question"]["question_id"])
        card = state["waiting_question"]
        assert f"{index + 1}/{len(calls)}" in card["question"]
        assert "category=" not in card["question"] and "仅审核" not in card["question"]
        state = await graph.answer(thread_id="batch", question_id=card["question_id"], permission_only=True,
                                   answer="不允许" if index and mode == "deny_second" else "允许一次")
    main.bind_tools.return_value.ainvoke.assert_awaited_once()
    if mode == "deny_second":
        assert api.await_count == 1 and invoke.await_count == 1 and "拒绝" in state["message"]
        return
    assert state["message"] == "训练建议" and invoke.await_count == 2
    messages = invoke.await_args.args[0]
    assert [item["id"] for item in messages[2].tool_calls] == [item["id"] for item in calls]
    assert [item.tool_call_id for item in messages[3:]] == [item["id"] for item in calls]
    assert messages[3].status == ("error" if mode == "failed_first" else "success")
    assert "private-error" not in str(messages)
    assert [item.args[0].arguments for item in api.await_args_list] == [
        ["?category=11&format=json"], ["?category=12&format=json"]]
    assert reader.read.call_count == (2 if mode == "mixed" else 1)


@pytest.mark.asyncio
async def test_api_remember_tool_and_reask_after_denial(tmp_path):
    """API 工具的授权跨站点生效，清除后拒绝不会影响下次请求。"""
    first = api_request("one", 11)
    other = api_request("other", 13)
    other["args"]["target"] = "https://other.example.org/items/?limit=1"
    api = AsyncMock(return_value={"count": 1})
    graph, _, _, _, _ = build_search_graph(tmp_path, [
        AIMessage(content="", tool_calls=[first, other]), AIMessage(content="完成"),
        AIMessage(content="", tool_calls=[other]), AIMessage(content="", tool_calls=[other])], api_get=api)
    state = await graph.run(thread_id="initial", question="增肌")
    assert state["permission_scope"] == "tool:api"
    saved = {"scopes": [state["permission_scope"]]}
    done = await graph.answer(thread_id="initial", question_id=state["waiting_question"]["question_id"],
                              answer="始终允许", permission_only=True, access_permissions=saved)
    assert done["message"] == "完成" and api.await_count == 2
    card = await graph.run(thread_id="new", question="增肌")
    assert "limit=1" not in str(card)
    denied = await graph.answer(thread_id="new", question_id=card["waiting_question"]["question_id"],
                                answer="不允许", permission_only=True)
    assert "拒绝" in denied["message"] and api.await_count == 2
    retry = await graph.run(thread_id="again", previous_task_id="new", question="增肌")
    assert retry["status"] == "awaiting_user" and retry["permission_scope"] == card["permission_scope"]
    assert retry["waiting_question"]["question_id"] != card["waiting_question"]["question_id"]


@pytest.mark.asyncio
async def test_four_searches_remember_tool_across_tasks(tmp_path):
    """首项始终允许后同批四次搜索不中断，后续任务复用搜索权限，独立 API 仍需询问。"""
    searches = [{"id": str(i), "name": "search_web", "args": {"query": f"查询{i}"}} for i in range(5)]
    graph, _, _, invoke, client = build_search_graph(tmp_path, [
        AIMessage(content="", tool_calls=searches[:4]), AIMessage(content="完成四次"),
        AIMessage(content="", tool_calls=[searches[4], api_request("api", 1)])], api_get=AsyncMock())
    first = await graph.run(thread_id="four", question="增肌")
    assert "1/4" in first["waiting_question"]["question"] and first["permission_scope"] == "tool:search_web"
    saved = {"scopes": [first["permission_scope"]]}
    done = await graph.answer(thread_id="four", question_id=first["waiting_question"]["question_id"],
                              answer="始终允许", permission_only=True, access_permissions=saved)
    assert done["message"] == "完成四次" and client.search.await_count == 4 and invoke.await_count == 2
    next_task = await graph.run(thread_id="five", question="增肌", access_permissions=saved)
    assert client.search.await_count == 5 and next_task["permission_scope"] == "tool:api"


@pytest.mark.asyncio
@pytest.mark.parametrize("extension", ["js", "py"])
@pytest.mark.parametrize("decision", ["允许一次", "不允许", "安装失败", "清单变化", "分开审批", "中断"])
async def test_script_dependency_review(tmp_path, monkeypatch, extension, decision):
    """用临时技能和安装器替身验证独立审批、失败停止、成功恢复与第二次复用。"""
    import sys
    from integrations.skills import local_process

    target = f"scripts/report.{extension}"
    proposal = {"operation": "script", "target": target}
    instructions = f"读取并执行 {target}"
    if extension == "js":
        # 模型仅提交说明原文，实际安装必须限定在当前技能目录。
        proposal["install_command"] = "npm install -g sample-lib"
        instructions += "\nnpm install -g sample-lib"
    replies = [skill_call("read_skill", {"skill_id": "travel", "resource_path": target}, "src"),
               skill_call("SkillNextAction", proposal, "report"), AIMessage(content="完成")]
    graph, invoke, _ = build_cli_graph(tmp_path, instructions, replies * 2)
    root = tmp_path / "travel"
    (root / "scripts").mkdir()
    (root / target).write_text("print(1)" if extension == "py" else "console.log(1)", encoding="utf8")
    if extension == "py":
        (root / "requirements.txt").write_text("sample-lib>=1.0", encoding="utf8")
    # 模拟用户目录，与被 Uvicorn 监听的项目分离，不读写真实用户缓存。
    from pathlib import Path
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    interpreter = None

    async def process(stage):
        """只模拟已经授权的进程副作用，不联网或实际安装。"""
        nonlocal interpreter
        assert stage.script_root == str(root)
        if not stage.install:
            assert stage.argv == (target,)
            assert stage.program == (str(interpreter) if extension == "py" else "node")
            return 0, "报告", False
        if decision == "安装失败":
            return 1, "", False
        if decision == "中断" and stage.argv[0] != "venv":
            # 复现环境创建成功后安装器收到 Windows 控制台中断。
            return 0xC000013A, "", False
        if stage.program == "npm":
            assert "--ignore-scripts" in stage.argv and "-g" not in stage.argv
            package = root / "node_modules/sample-lib"
            package.mkdir(parents=True)
            (package / "package.json").write_text("{}", encoding="utf8")
        elif stage.argv[0] == "venv":
            environment = Path(stage.argv[-1])
            assert environment.is_relative_to(home) and not environment.is_relative_to(root)
            interpreter = environment / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
            interpreter.parent.mkdir(parents=True)
            interpreter.touch()
        else:
            assert stage.argv[-1] == "sample-lib>=1.0"
            assert Path(stage.argv[stage.argv.index("--python") + 1]) == interpreter.parent.parent
        return 0, "", False

    run = AsyncMock(side_effect=process)
    monkeypatch.setattr(local_process, "run_process", run)
    monkeypatch.setattr(local_process, "find_program", lambda name: name)
    saved = {"scopes": [] if decision == "分开审批" else ["tool:script"]}
    state = await graph.run(thread_id="deps", question="报告", access_permissions=saved)
    card = state["waiting_question"]
    assert state["permission_scope"] == "tool:install_dependencies" and "sample-lib" in card["question"]
    assert str(home) not in card["question"]
    run.assert_not_awaited()
    if decision == "清单变化":
        # 授权窗口内新增或更换声明，不能用此前的许可安装另一组包。
        if extension == "py":
            (root / "requirements.txt").write_text("other-lib", encoding="utf8")
        else:
            (root / "package.json").write_text('{"dependencies":{"other-lib":"1.0.0"}}', encoding="utf8")
    answer = "不允许" if decision == "不允许" else "允许一次"
    state = await graph.answer(thread_id="deps", question_id=card["question_id"], answer=answer,
                               permission_only=True, access_permissions=saved)
    if decision == "分开审批":
        assert state["permission_scope"] == "tool:script" and invoke.await_count == 2
        assert all(item.args[0].install for item in run.await_args_list)
        saved = {"scopes": ["tool:script"]}
        state = await graph.answer(thread_id="deps", question_id=state["waiting_question"]["question_id"],
                                   answer="始终允许", permission_only=True, access_permissions=saved)
    elif decision == "中断":
        assert "被中断" in state["message"] and invoke.await_count == 2
        assert all(item.args[0].install for item in run.await_args_list)
        return
    elif decision != "允许一次":
        assert run.await_count == (1 if decision == "安装失败" else 0)
        assert invoke.await_count == 2 and state["message"] != "完成"
        return
    assert state["message"] == "完成" and invoke.await_count == 3
    count = run.await_count
    again = await graph.run(thread_id="reuse", question="报告", access_permissions=saved)
    assert again["message"] == "完成" and run.await_count == count + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("code,stderr,expected", [
    (1, "Too Many Requests", "频率限制"),
    (1, "服务提示可能临时限流", "频率限制"),
    (3, "unexpected failure", "退出码 3"),
    (0, "", "没有返回标准输出"),
])
async def test_command_failure_summary(tmp_path, monkeypatch, code, stderr, expected):
    """模拟程序输出，区分失败和空结果。失败不得重试，也不应公开错误原文。"""
    import asyncio
    from integrations.skills import local_process

    graph, invoke, _ = build_cli_graph(tmp_path, "运行 sample-cli", [
        skill_call("SkillNextAction", {"operation": "command", "target": "sample-cli"}, "run")])
    process = Mock(stdout=asyncio.StreamReader(), stderr=asyncio.StreamReader(), returncode=code)
    process.wait = AsyncMock(return_value=code)
    process.stdout.feed_eof()
    process.stderr.feed_data((stderr + " private-detail").encode())
    process.stderr.feed_eof()
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(local_process, "find_program", lambda name: name)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    state = await graph.run(thread_id="errors", question="运行样例", access_permissions={"scopes": ["tool:command"]})
    assert expected in state["message"] and "private-detail" not in state["message"]
    assert spawn.await_count == invoke.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("extension,language,spec", [
    ("py", "python", "sample-dist==2.0"), ("js", "javascript", "sample-dist@2.0"),
    ("py", "python", "--extra-index-url"), ("py", "javascript", "other-lib"),
])
async def test_script_header_dependencies(tmp_path, monkeypatch, extension, language, spec):
    """只使用当前语言的头部声明，选项注入应停止。安装或运行均须待用户审批。"""
    from integrations.skills import local_process

    target = f"scripts/report.{extension}"
    graph, _, _ = build_cli_graph(tmp_path, "运行报告", [
        skill_call("read_skill", {"skill_id": "travel", "resource_path": target}, "read"),
        skill_call("SkillNextAction", {"operation": "script", "target": target}, "run")])
    folder = tmp_path / "travel"
    entry = folder / "SKILL.md"
    entry.write_text(f"---\nname: demo\ndescription: 示例\ndependency:\n  {language}:\n    - {spec}\n---\n执行 {target}", encoding="utf8")
    (folder / "scripts").mkdir()
    (folder / target).write_text("# sample", encoding="utf8")
    monkeypatch.setattr(local_process, "find_program", lambda name: name)
    run = AsyncMock()
    monkeypatch.setattr(local_process, "run_process", run)
    state = await graph.run(thread_id="metadata", question="生成报告")
    run.assert_not_awaited()
    if spec.startswith("--"):
        assert state["status"] == "interrupted" and "未安装" in state["message"]
    elif spec == "other-lib":
        assert state["permission_scope"] == "tool:script"
    else:
        assert state["permission_scope"] == "tool:install_dependencies"
        assert spec in state["waiting_question"]["question"]


@pytest.mark.asyncio
async def test_empty_script_result_followup(tmp_path, monkeypatch):
    """脚本正常返回空列表后，两轮追问复用结果，重复选项不导致中断或重跑。"""
    from integrations.skills import local_process

    target = "scripts/search.js"
    graph, _, _ = build_cli_graph(tmp_path, "运行搜索", [
        skill_call("read_skill", {"skill_id": "travel", "resource_path": target}, "src"),
        skill_call("SkillNextAction", {"operation": "script", "target": target}, "run"),
        skill_call("AskUserInput", {"question": "更换条件吗？", "reason": "没有匹配结果。"}, "ask"),
        skill_call("AskUserInput", {"question": "选择范围？", "reason": "需要确认范围。",
                                     "options": ["近期", "全部", " 近期 "]}, "again")])
    (tmp_path / "travel/scripts").mkdir()
    (tmp_path / "travel" / target).write_text("console.log('[]')", encoding="utf8")
    monkeypatch.setattr(local_process, "find_program", lambda name: name)
    run = AsyncMock(return_value=(0, "[]", False))
    monkeypatch.setattr(local_process, "run_process", run)
    first = await graph.run(thread_id="empty", question="查询", access_permissions={"scopes": ["tool:script"]})
    assert first["status"] == "awaiting_user"
    second = await graph.run(thread_id="follow", previous_task_id="empty", question="换一下")
    assert second["status"] == "awaiting_user" and second["waiting_question"]["options"] == ["近期", "全部"]
    run.assert_awaited_once()
