"""用离线模型替身捕获实际请求，验证字段边界和来源还原。"""

import json
from unittest.mock import AsyncMock, Mock

import pytest

from agents.materials.request_analysis_agent import RequestAnalysisAgent
from agents.web.web_research_agent import WebResearchAgent
from models.materials.request_analysis import OutlineSkillChoice, RequestAnalysis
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
async def test_skill_selection_uses_resolved_topic():
    """历史要点仅用于意图判断，技能匹配收到已确定的本轮主题。"""
    model, catalog = Mock(), AsyncMock()
    analyzer, selector = AsyncMock(), AsyncMock()
    model.with_structured_output.side_effect = [analyzer, selector]
    catalog.ainvoke.return_value = {"items": [{"skill_id": "travel", "description": "旅游规划"}]}
    analyzer.ainvoke.return_value = RequestAnalysis(source_mode="web", topic="旅行")
    selector.ainvoke.return_value = OutlineSkillChoice(skill_id="travel")
    agent = RequestAnalysisAgent(model=model, prompt="", skill_prompt="", list_skills=catalog)
    outcome = await agent.analyze(message="安排旅行", has_file=False, previous_points=("旧资料",))
    assert outcome.plan.skill_id == "travel"
    assert "旧资料" in analyzer.ainvoke.await_args.args[0][1][1]
    request = json.loads(selector.ainvoke.await_args.args[0][1][1])
    assert request == {"message": "安排旅行", "本轮主题": "旅行", "本轮技能目录": {"travel": "旅游规划"}}
