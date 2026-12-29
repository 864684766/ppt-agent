"""离线重放续轮计划，验证资料复用、定向搜索和页面快照。"""

from unittest.mock import AsyncMock

import pytest

from domain.materials.material_outline_draft import draft_from_material_points
from models.materials.request_analysis import RequestAnalysis, RequestAnalysisResult
from workflows.materials.conversation_workflow.conversation_workflow import ConversationWorkflow


@pytest.mark.asyncio
async def test_followup_then_extend():
    """同一主题先做概览，再联网新增一页，随后只在该页补充用户提供的事实。"""
    planner, research, summary = AsyncMock(), AsyncMock(), AsyncMock()
    plans = [
        RequestAnalysis(source_mode="existing", topic="玻璃海", user_quotes=["涠洲岛位于北海"]),
        RequestAnalysis(source_mode="web", topic="玻璃海"),
        RequestAnalysis(source_mode="existing", topic="玻璃海", outline_action="extend",
                        target_title="涠洲岛景观", user_quotes=["观赏效果受天气影响"]),
        RequestAnalysis(source_mode="existing", outline_action="replace", target_title="不存在的页面"),
    ]
    planner.analyze.side_effect = [RequestAnalysisResult(status="completed", plan=plan, error_code=None,
                                                         message="完成") for plan in plans]
    research.run.return_value = {"report": None, "page_extractions": [{
        "candidate_id": "island", "points": [{"content": "海边有白沙滩", "candidate_ids": ["island"]}]}]}
    titles = iter(["目的地概览", "涠洲岛景观", "观赏条件"])

    def compose(**kwargs):
        """kwargs 是工作流传给汇总器的参数。用已收集要点生成带引用的单页样本。"""
        draft = draft_from_material_points(kwargs["points"])
        draft.outline.slides[0].title = next(titles)
        return draft

    summary.summarize.side_effect = compose
    workflow = ConversationWorkflow(request_agent=planner, web_workflow=research,
                                    file_workflow=AsyncMock(), summary_agent=summary)
    first = await workflow.run(thread_id="a", question="介绍玻璃海，涠洲岛位于北海")
    second = await workflow.run(thread_id="b", access_permissions={"scopes": ["network:web-research"]}, previous_task_id="a", question="详细介绍一下涠洲岛的玻璃海")
    assert second["status"] == "completed"
    assert "涠洲岛" in research.run.await_args.kwargs["question"]
    assert "只生成一张专题页" in summary.summarize.await_args.kwargs["question"]
    # 复用旧引用同时新增网页依据，接口只交付这一次生成的页面。
    assert len(second["outline"]["slides"]) == 1
    assert second["summary_inputs"][0] == first["summary_inputs"][0]
    assert len(second["summary_inputs"]) == 2
    third = await workflow.run(thread_id="c", previous_task_id="b",
                               question="给涠洲岛景观页补充：观赏效果受天气影响")
    assert third["status"] == "completed"
    pages = (await workflow._previous_materials("c"))["prior_outline"]["slides"]
    assert pages[0] == first["outline"]["slides"][0]
    assert len(pages) == 2 and pages[1]["title"] == "涠洲岛景观"
    assert len(pages[1]["bullets"]) == 3
    # 未找到旧页时询问，不能将修改意图自动降级为新建。
    missing = await workflow.run(thread_id="d", previous_task_id="c", question="修改不存在的页面")
    assert missing["status"] == "awaiting_user"
    research.run.assert_awaited_once()
    assert summary.summarize.await_count == 3


@pytest.mark.asyncio
async def test_target_page_title_is_passed_to_search():
    """按页序号补充资料时，搜索规划能看到分析阶段确定的目标页标题。"""
    from langchain_core.runnables import RunnableConfig

    workflow = ConversationWorkflow.__new__(ConversationWorkflow)
    workflow._web = AsyncMock()
    workflow._web.run.return_value = {"status": "collected"}
    state = {
        "question": "在第三页补充应急处置", "prior_topic": "海洋生物",
        "analysis": {"plan": {"target_title": "蓝环章鱼", "execution_order": "single"}},
        "file": None, "target_count": 2,
    }
    config: RunnableConfig = {"configurable": {"thread_id": "followup"}}
    await workflow._collect_web(state, config)
    question = workflow._web.run.await_args.kwargs["question"]
    assert "本轮指定的大纲页面：蓝环章鱼" in question


def test_single_page_keeps_evidence_and_explicit_multiple_pages():
    """模型擅自分页时保留全部引用，首稿和用户明确指定多页时保留分页。"""
    from domain.materials.outline_revision import apply_page_scope
    from models.materials.material_summary import MaterialInputPoint, MaterialReference

    points = [MaterialInputPoint(point_id=str(i), content=f"要点{i}",
              references=[MaterialReference(kind="user", source_id="user")]) for i in range(6)]
    draft = draft_from_material_points(points)
    assert len(draft.outline.slides) == 2
    assert apply_page_scope(draft, {}) is draft
    state = {"prior_outline": {"title": "已有"}, "analysis": {"plan": {"outline_action": "append"}}}
    single = apply_page_scope(draft, state)
    assert len(single.outline.slides) == 1
    assert [b.point_ids for b in single.outline.slides[0].bullets] == [[str(i)] for i in range(6)]
    state["analysis"]["plan"]["outline_action"] = "append_many"
    assert apply_page_scope(draft, state) is draft
