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

@pytest.mark.asyncio
async def test_first_skill_outline_retains_citations_without_second_model_call():
    from models.materials.material_summary import SkillOutlineCopy
    from models.materials.request_analysis import RequestAnalysisResult
    from workflows.materials.outline_preview import outline_preview

    plan = RequestAnalysis(source_mode="skill", skill_id="garden", execution_order="single",
                           needs_clarification=False, clarification=None, reason="园艺")
    request = Mock(analyze=AsyncMock(return_value=RequestAnalysisResult(status="completed", plan=plan,
                                                                        message="已匹配", error_code=None)))
    summary = AsyncMock()
    summary.prepare_skill_outline.return_value = SkillOutlineCopy(
        title="阳台种植", slides=[{"title":"育苗", "bullets":["选种","播种"]}])
    workflow = MaterialCollectionWorkflow(request_agent=request, read_skill=Mock(ainvoke=AsyncMock(
        return_value={"content":"技能说明"})), summary_agent=summary, file_agent=AsyncMock(), web_workflow=AsyncMock())
    preview = Mock()
    token = outline_preview.set(preview)
    try:
        result = await workflow.run(thread_id="first", question="介绍阳台种植")
    finally:
        outline_preview.reset(token)
    assert result["status"] == "completed" and result["outline_error"] is None
    assert preview.call_args.args[0].model_dump() == result["outline"]
    ids = [p["point_id"] for p in result["summary_inputs"]]
    assert ids == ["skill:garden:1", "skill:garden:2"]
    assert ids == [b["point_ids"][0] for b in result["outline"]["slides"][0]["bullets"]]
    assert result["report"]["source_count"] == 1
    summary.summarize.assert_not_awaited()
    summary.prepare_skill_notes.assert_not_awaited()
