"""在真实目录、读取工具与对话图之间注入模型替身，只验证技能入口激活。"""

import json
from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.messages import AIMessage

from agents.materials.request_analysis_agent import RequestAnalysisAgent
from domain.skills.skill_reader_contract import SkillReadError
from integrations.skills.local_skill_catalog import LocalSkillCatalog
from integrations.skills.local_skill_reader import LocalSkillReader
from tools.skills.list_skills_tool import create_list_skills_tool
from tools.skills.read_skill_tool import create_read_skill_tool
from workflows.materials.conversation_workflow.conversation_workflow import ConversationWorkflow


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
async def test_load_entry_once(tmp_path):
    """主模型根据元数据请求入口，实际读取后结束，不再次调用模型或启动其他任务。"""
    call = {"id": "one", "name": "read_skill", "args": {"skill_id": "travel"}}
    agent, model, reader = build_activation(tmp_path, [call])
    web, summary, files = AsyncMock(), AsyncMock(), AsyncMock()
    workflow = ConversationWorkflow(request_agent=agent, web_workflow=web,
                                    file_workflow=files, summary_agent=summary)
    state = await workflow.run(thread_id="trip", question="安排旅行")
    assert [tool.name for tool in model.bind_tools.call_args.args[0]] == ["read_skill"]
    invoke = model.bind_tools.return_value.ainvoke
    invoke.assert_awaited_once()
    payload = json.loads(invoke.await_args.args[0][1][1])
    assert payload["skills"] == {"travel": {"name": "guide", "description": "旅游规划"}}
    reader.read.assert_called_once_with(skill_id="travel", resource_path="SKILL.md")
    assert state["analysis"]["status"] == "skill_loaded" and state["analysis"]["plan"] is None
    assert state["status"] == "interrupted" and state["waiting_question"] is None
    assert "SKILL.md" in state["message"] and "仅入口可见的内容" not in str(state)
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
