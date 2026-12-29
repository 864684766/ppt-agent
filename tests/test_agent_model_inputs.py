"""用离线模型替身捕获实际请求，验证字段边界和来源还原。"""

import json
from unittest.mock import AsyncMock, Mock

import pytest

from agents.materials.request_analysis_agent import RequestAnalysisAgent
from agents.web.web_research_agent import WebResearchAgent
from models.materials.request_analysis import RequestAnalysis
from models.web.research_contract import SearchReview
from models.web.web_research_summary import WebPageSelection
from workflows.web.web_research_workflow.web_research_workflow import WebResearchWorkflow


@pytest.mark.asyncio
async def test_web_requests_keep_sources_local():
    """模拟两篇网页的候选筛选和分段提炼，检查引用、去重和网页统计的边界。"""
    model = Mock()
    reviewer, extractor = AsyncMock(), AsyncMock()
    model.with_structured_output.side_effect = [AsyncMock(), reviewer, extractor]
    agent = WebResearchAgent(model=model, search_tool=AsyncMock(), query_prompt="", review_prompt="",
                             page_prompt="", page_retry_prompt="")
    candidates = [{"candidate_id": "web_" + letter * 64, "title": letter, "snippet": "摘要",
                   "url": "https://example.org/" + letter, "published_date": None} for letter in "ab"]
    # 模拟选中第二条并重复选择，未知编号不得指向其他来源。
    reviewer.ainvoke.return_value = SearchReview(relevant_ids=["c2", "c2", "c9"])
    review = await agent.review(question="介绍", candidates=candidates)
    selected = candidates[1]
    assert review.relevant_ids == [selected["candidate_id"]]
    assert "web_" not in reviewer.ainvoke.await_args.args[0]

    workflow = WebResearchWorkflow.__new__(WebResearchWorkflow)
    workflow._web_agent, workflow._fetch_tool = agent, AsyncMock()
    workflow._extraction_concurrency = 1
    links = [{"text": "详情", "url": "https://example.org/details"}]
    workflow._fetch_tool.ainvoke.return_value = {
        "title": "标题", "requested_url": selected["url"], "final_url": selected["url"],
        "text": "甲" * 3100, "links": links, "truncated": True, "returned_chars": 3100,
        "extracted_chars": 5000, "fetched_at": "2026-01-01", "extra": "内部统计"}
    extractor.ainvoke.return_value = WebPageSelection(points=["事实"], follow_links=[links[0]["url"]])
    state = {"accepted": candidates, "question": "介绍", "read_index": 1, "pages": [], "page_extractions": []}
    update = await workflow._fetch(state)
    first, second = [json.loads(call.args[0].split("网页数据：", 1)[1])
                     for call in extractor.ainvoke.await_args_list]
    assert first == {"title": "标题", "text": "甲" * 3000, "links": links}
    assert second == {"title": "标题", "text": "甲" * 100}
    assert update["pages"][0]["truncated"] is True
    assert update["accepted"][-1]["url"] == links[0]["url"]
    record = update["page_extractions"][0]
    assert set(record) == {"candidate_id", "points"}
    assert all(point["candidate_ids"] == review.relevant_ids for point in record["points"])
    # 换地址但保留同一份正文，确保工作流仍能通过正文摘要跳过重复调用。
    workflow._fetch_tool.ainvoke.return_value["final_url"] = candidates[0]["url"]
    await workflow._fetch({**state, **update, "read_index": 0})
    assert extractor.ainvoke.await_count == 2


@pytest.mark.asyncio
async def test_skill_selection_in_followup():
    """续轮已有资料时也能一次选中技能，只给模型目录编号、名称与用途。"""
    model, catalog = Mock(), AsyncMock()
    analyzer = AsyncMock()
    model.with_structured_output.return_value = analyzer
    catalog.ainvoke.return_value = {"items": [
        {"skill_id": "travel", "name": "guide", "description": "旅游规划", "version": "1"}]}
    analyzer.ainvoke.return_value = RequestAnalysis(source_mode="existing", topic="旅行", skill_id="travel")
    agent = RequestAnalysisAgent(model=model, prompt="", list_skills=catalog)
    outcome = await agent.analyze(message="继续安排旅行", has_file=False, previous_points=("旧资料",))
    assert outcome.plan.skill_id == "travel"
    analyzer.ainvoke.assert_awaited_once()
    catalog.ainvoke.assert_awaited_once_with({})
    request = json.loads(analyzer.ainvoke.await_args.args[0][1][1])
    assert request["previous_point_samples"] == ["旧资料"]
    assert request["skills"] == {"travel": {"name": "guide", "description": "旅游规划"}}


@pytest.mark.asyncio
async def test_unknown_skill_rejected():
    """目录为空时拒绝模型虚构的编号，不能进入读取或普通资料分支。"""
    model = Mock()
    model.with_structured_output.return_value.ainvoke = AsyncMock(
        return_value=RequestAnalysis(source_mode="web", skill_id="missing"))
    outcome = await RequestAnalysisAgent(model=model, prompt="").analyze(message="查航班", has_file=False)
    assert outcome.plan is None and outcome.error_code == "invalid_plan"
