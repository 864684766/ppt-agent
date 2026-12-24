"""验证主题切换、空资料和技能与网页共同执行的工作流。"""

from workflows.materials.conversation_workflow.conversation_report import _finalize_outline

import asyncio
from unittest.mock import AsyncMock

from agents.materials.request_analysis_agent import RequestAnalysisAgent
from domain.materials.material_outline_draft import draft_from_material_points
from models.materials.request_analysis import RequestAnalysis, RequestAnalysisResult
from workflows.materials.conversation_workflow.conversation_workflow import ConversationWorkflow


def outcome(plan: RequestAnalysis) -> RequestAnalysisResult:
    """构造模型替身的成功结果，plan 是预设的本轮判断。"""
    return RequestAnalysisResult(status="completed", plan=plan, error_code=None, message="完成")


def test_skill_choice_does_not_skip_web_source_analysis():
    """已有匹配技能时仍执行来源判断，保留模型选出的网页分支。"""
    async def replay():
        agent = RequestAnalysisAgent.__new__(RequestAnalysisAgent)
        # 匹配步骤只返回目录编号，来源判断仍由需求模型完成。
        agent._match_outline_skill = AsyncMock(return_value="career")
        agent._model = AsyncMock()
        agent._model.ainvoke.return_value = RequestAnalysis(source_mode="web", topic_relation="new")
        agent._prompt = "判断来源"
        agent._recovery_prompt = ""
        analysis = await agent.analyze(message="搜索资料制定职业规划", has_file=False)
        assert analysis.plan.source_mode == "web" and analysis.plan.skill_id == "career"
        agent._model.ainvoke.assert_awaited_once()

    asyncio.run(replay())


def test_new_topic_discards_old_material_and_uses_skill_and_search():
    """新规划读取技能和网页，汇总不得出现旧主题正文。"""
    async def replay():
        request_agent = AsyncMock()
        request_agent.analyze.return_value = outcome(RequestAnalysis(
            source_mode="web", skill_id="career", topic_relation="new"))
        web_workflow = AsyncMock()
        web_workflow.run.return_value = {"report": None, "page_extractions": [{
            "candidate_id": "career_page", "points": [{"content": "持续提升工程能力", "candidate_ids": ["career_page"]}]}]}
        skill_reader = AsyncMock()
        skill_reader.ainvoke.return_value = {"content": "职业规划方法"}
        summary_agent = AsyncMock()
        summary_agent.prepare_skill_notes.return_value = ["制定成长目标"]
        summary_agent.summarize.side_effect = lambda **kwargs: draft_from_material_points(kwargs["points"])
        workflow = ConversationWorkflow(request_agent=request_agent, web_workflow=web_workflow,
                                        file_workflow=AsyncMock(), summary_agent=summary_agent,
                                        read_skill=skill_reader)
        old_outline = {"title": "西游记", "slides": [{"title": "人物", "role": "content",
                       "bullets": [{"content": "孙悟空", "point_ids": ["manual:1"]}]}]}
        await workflow._graph.aupdate_state({"configurable": {"thread_id": "old"}},
            {"question": "介绍西游记", "status": "completed", "outline": old_outline,
             "waiting_question": None}, as_node="finalize")
        result = await workflow.run(thread_id="new", previous_task_id="old",
                                    question="参考网上资料做一份程序员职业规划")
        assert result["outline"]
        assert all("孙悟空" not in item["content"] for item in result["summary_inputs"])
        assert "西游记" not in web_workflow.run.await_args.kwargs["question"]
        skill_reader.ainvoke.assert_awaited_once()
        web_workflow.run.assert_awaited_once()

    asyncio.run(replay())


def test_empty_existing_uses_search_or_asks_when_offline():
    """空资料在允许联网时获取资料，禁止联网时询问并保留任务。"""
    async def replay(allow_web: bool):
        request_agent = AsyncMock()
        request_agent.analyze.return_value = outcome(RequestAnalysis(source_mode="existing"))
        web_workflow = AsyncMock()
        web_workflow.run.return_value = {"report": None, "page_extractions": [{
            "candidate_id": "career_page", "points": [{"content": "五年职业规划", "candidate_ids": ["career_page"]}]}]}
        summary_agent = AsyncMock()
        summary_agent.summarize.side_effect = lambda **kwargs: draft_from_material_points(kwargs["points"])
        workflow = ConversationWorkflow(request_agent=request_agent, web_workflow=web_workflow,
                                        file_workflow=AsyncMock(), summary_agent=summary_agent)
        result = await workflow.run(thread_id="career", question="程序员五年职业规划", allow_web=allow_web)
        if allow_web:
            assert result["outline"]
            web_workflow.run.assert_awaited_once()
        else:
            assert result["status"] == "awaiting_user" and result["question_kind"] == "clarification"
            web_workflow.run.assert_not_awaited()

    asyncio.run(replay(True))
    asyncio.run(replay(False))


def test_intro_switch_and_explicit_return_to_old_topic():
    """介绍直接生成页面，新主题隔离旧资料，明确点名后恢复该主题。"""
    async def replay():
        request_agent = AsyncMock()
        request_agent.analyze.side_effect = [
            outcome(RequestAnalysis(source_mode="existing", topic_relation="new", topic="软考",
                                    user_quotes=["第一阶段学习项目管理"])),
            outcome(RequestAnalysis(source_mode="web", topic_relation="new", topic="西游记")),
            outcome(RequestAnalysis(source_mode="existing", topic_relation="continue", topic="软考")),
        ]
        summary_agent = AsyncMock()
        summary_agent.summarize.side_effect = lambda **kwargs: draft_from_material_points(kwargs["points"])
        research = AsyncMock()
        research.run.return_value = {"report": None, "page_extractions": [{
            "candidate_id": "journey_guide", "points": [{"content": "唐僧师徒西天取经", "candidate_ids": ["journey_guide"]}]}]}
        workflow = ConversationWorkflow(request_agent=request_agent, web_workflow=research,
                                        file_workflow=AsyncMock(), summary_agent=summary_agent)
        first = await workflow.run(thread_id="exam", question="做软考学习计划，第一阶段学习项目管理")
        second = await workflow.run(thread_id="journey", previous_task_id="exam", question="再给我介绍一下西游记")
        assert first["outline"] and second["outline"]
        assert [item["content"] for item in second["summary_inputs"]] == ["唐僧师徒西天取经"]
        assert "软考" not in research.run.await_args.kwargs["question"]
        # 当前主题已换到西游记，即使已有对象可猜，单独的整理指令也先让用户确认。
        waiting = await workflow.run(thread_id="ask", previous_task_id="journey", question="整理成大纲")
        assert waiting["status"] == "awaiting_user" and waiting["outline"] is None
        assert "哪个话题" in waiting["waiting_question"]["question"]
        assert request_agent.analyze.await_count == 2
        assert summary_agent.summarize.await_count == 2
        # 用户点名软考后复用软考原始资料，保留编号供前端识别已有页。
        resumed = await workflow.run(thread_id="resume", previous_task_id="ask", question="整理软考的内容")
        assert resumed["status"] == "completed"
        assert resumed["summary_inputs"] == first["summary_inputs"]
        assert "历史主题列表：软考、西游记" in request_agent.analyze.await_args.kwargs["message"]
        assert "西游记" not in summary_agent.summarize.await_args.kwargs["question"]
        research.run.assert_awaited_once()

    asyncio.run(replay())


def test_clarification_skips_skill_lookup():
    """缺少主题时直接询问，验证技能匹配没有消耗额外调用。"""
    async def replay():
        agent = RequestAnalysisAgent.__new__(RequestAnalysisAgent)
        agent._model = AsyncMock()
        agent._model.ainvoke.return_value = RequestAnalysis(source_mode="undetermined", clarification="哪个主题？")
        agent._prompt = "判断来源"
        agent._match_outline_skill = AsyncMock()
        analysis = await agent.analyze(message="整理一下", has_file=False)
        assert analysis.plan.clarification == "哪个主题？"
        agent._match_outline_skill.assert_not_awaited()

    asyncio.run(replay())


def test_four_usable_pages_complete_outline(caplog):
    """模拟五次读取的收尾状态，检查运维计数、完成提示和指定资料提醒。"""
    from workflows.web.web_research_workflow.web_research_workflow import WebResearchWorkflow

    # 模型已在四个网页提取到要点，第 4 个候选的读取失败单独记在报告中。
    extractions = [{"candidate_id": source, "points": [{"content": "相关内容", "candidate_ids": [source]}]}
                   for source in ("p1", "p2", "p3", "p5")]
    with caplog.at_level("INFO", logger=WebResearchWorkflow.__module__):
        research = WebResearchWorkflow._finalize({
            "defer_user_question": True, "workflow_error_kind": None, "review_timeout_candidates": [],
            "summary_length_exceeded": False, "page_extractions": extractions, "read_index": 5,
            "read_failures": [{"candidate_id": "p4", "reason": "网页读取超时"}], "unreviewed": [],
            "pages": [], "failed_attempts": 0, "provided_urls_only": False, "target_count": 5,
        })
    assert "attempted=5 usable=4 failed=1" in caplog.text
    assert research["report"]["source_count"] == 4
    # 网页报告保留失败详情，有大纲时用户只看到成功提示。
    report = {"issues": research["report"]["issues"], "source_count": 4, "target_source_count": 5}
    completed = _finalize_outline({"outline_error": None}, report)
    assert (completed["status"], completed["message"], completed["waiting_question"]) == ("completed", "大纲已生成。", None)
    report["issues"].append({"type": "source_requirement"})
    # 指定资料缺口保留在报告中，完成提示按当前约定统一显示。
    assert _finalize_outline({"outline_error": None}, report)["message"] == "大纲已生成。"
    assert report["issues"][-1]["type"] == "source_requirement"
