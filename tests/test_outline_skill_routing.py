"""本地动态目录路由回归，隔离模型、搜索与外部服务。"""
from unittest.mock import AsyncMock, Mock

import pytest

from agents.materials.request_analysis_agent import RequestAnalysisAgent
from integrations.skills.local_skill_catalog import LocalSkillCatalog
from integrations.skills.local_skill_reader import LocalSkillReader
from models.materials.request_analysis import OutlineSkillChoice, RequestAnalysis
from tools.skills.list_skills_tool import create_list_skills_tool
from tools.skills.read_skill_tool import create_read_skill_tool
from workflows.materials.material_collection_workflow import MaterialCollectionWorkflow


@pytest.mark.asyncio
async def test_new_skill_discovered_and_failed_read_stops(tmp_path):
    chat = Mock()
    source = AsyncMock(return_value=RequestAnalysis(source_mode="web", execution_order="single",
        needs_clarification=False, clarification=None, reason="查找资料"))
    select = AsyncMock(return_value=OutlineSkillChoice(skill_id="garden"))
    chat.with_structured_output.side_effect = lambda schema, **_: Mock(ainvoke=select if schema is OutlineSkillChoice else source)
    agent = RequestAnalysisAgent(model=chat, prompt="", list_skills=create_list_skills_tool(
        catalog=LocalSkillCatalog(directory=tmp_path)))
    assert (await agent.analyze(message="做园艺入门PPT", has_file=False)).plan.source_mode == "web"
    folder = tmp_path / "garden"
    folder.mkdir()
    entry = folder / "SKILL.md"
    entry.write_text("---\nname: garden\ndescription: Gardening and plants\n---\n盆栽育苗", encoding="utf8")
    plan = await agent.analyze(message="做园艺入门PPT", has_file=False)
    assert plan.plan.skill_id == "garden"
    source.assert_awaited_once()
    reader = create_read_skill_tool(reader=LocalSkillReader(directory=tmp_path))
    # 模拟发现成功后、读取前技能被移除。
    entry.unlink()
    web = AsyncMock()
    workflow = MaterialCollectionWorkflow(request_agent=Mock(analyze=AsyncMock(return_value=plan)),
        read_skill=reader, summary_agent=AsyncMock(), file_agent=AsyncMock(), web_workflow=web)
    outcome = await workflow.run(thread_id="read-failure", question="做园艺入门PPT")
    assert outcome["status"] == "interrupted" and outcome["outline"] is None
    web.run.assert_not_awaited()
