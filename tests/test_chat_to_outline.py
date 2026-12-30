"""重放普通对话转大纲的来源选择，外部请求均用替身。"""

import asyncio
import json

import pytest
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from langchain_core.output_parsers import PydanticOutputParser

from agents.materials.request_analysis_agent import RequestAnalysisAgent
from domain.materials.material_outline_draft import draft_from_material_points
from models.materials.request_analysis import RequestAnalysis
from workflows.materials.conversation_workflow.conversation_workflow import ConversationWorkflow


def build_agent(plans):
    """plans 按调用顺序提供结构化计划或解析异常。"""
    model = Mock()
    model.with_structured_output.return_value = AsyncMock()
    model.with_structured_output.return_value.ainvoke.side_effect = plans
    prompt = Path(__file__).parents[1] / "prompts/materials/request_analysis.md"
    return RequestAnalysisAgent(model=model, prompt=prompt.read_text(encoding="utf-8")), model


@pytest.mark.parametrize("resume_task", [True, False])
def test_choose_then_generate_outline(resume_task):
    """比较并选择的交互留在对话，选定人物后生成大纲。"""
    async def replay():
        agent, model = build_agent([
            RequestAnalysis(source_mode="chat", reply="熊大和熊二是兄弟，光头强是人类。",
                            clarification="先介绍谁？", options=["熊大", "熊二", "光头强"]),
            RequestAnalysis(source_mode="web", topic_relation="new", topic="光头强", user_quotes=["光头强"]),
            RequestAnalysis(source_mode="existing"),
        ])
        research = AsyncMock()
        research.run.return_value = {"report": None, "page_extractions": [{
            "candidate_id": "character", "points": [{"content": "光头强是一名伐木工。", "candidate_ids": ["character"]}]}]}
        summary = AsyncMock()
        summary.summarize.side_effect = lambda **kwargs: draft_from_material_points(kwargs["points"])
        workflow = ConversationWorkflow(request_agent=agent, web_workflow=research,
                                        file_workflow=AsyncMock(), summary_agent=summary)
        comparison = await workflow.run(thread_id="compare", question="对比熊大、光头强、熊二，再让我选先介绍谁")
        assert comparison["status"] == "awaiting_user" and comparison["message"].startswith("熊大")
        # 选项直接恢复原任务，或通过聊天框另起一轮，两种入口都进入大纲流程。
        if resume_task:
            outline = await workflow.answer(thread_id="compare", question_id=comparison["waiting_question"]["question_id"],
                                            answer="光头强")
        else:
            outline = await workflow.run(thread_id="choose", previous_task_id="compare", question="光头强")
        # 澄清答案不代表同意联网，必须再次提交本轮授权编号。
        assert outline["permission_scope"] == "network:web-research"
        outline = await workflow.answer(thread_id="compare" if resume_task else "choose",
                                        question_id=outline["waiting_question"]["question_id"], answer="允许一次")
        assert outline["status"] == "completed" and outline["outline"]["slides"]
        assert [item["content"] for item in outline["summary_inputs"]] == ["光头强是一名伐木工。"]
        edited = await workflow.run(thread_id="edit", previous_task_id="compare" if resume_task else "choose", question="标题改短")
        assert edited["summary_inputs"] == outline["summary_inputs"]
        research.run.assert_awaited_once()
        model.ainvoke.assert_not_called()

    asyncio.run(replay())


def test_non_executing_plans_clear_skill():
    """直接构造计划即可清除未执行的选择，无需先调用 Agent 或读取目录。"""
    assert RequestAnalysis(source_mode="chat", reply="你好", skill_id="demo").skill_id is None
    assert RequestAnalysis(source_mode="web", clarification="哪天？", skill_id="demo").skill_id is None


def test_existing_question_precedes_source_check():
    """禁网时保留用户需要回答的日期问题，当前轮不启动查询。"""
    plan = RequestAnalysis(source_mode="web", clarification="哪天？", options=["今天", "明天"])
    agent, _ = build_agent([plan])
    outcome = asyncio.run(agent.analyze(message="查近期航班", has_file=False, allow_web=False))
    assert outcome.plan == plan


def test_no_web_and_no_points():
    """禁网时即使模型选择网页，也只询问用户。"""
    agent, model = build_agent([RequestAnalysis(source_mode="web")])
    outcome = asyncio.run(agent.analyze(message="整理成大纲", has_file=False, allow_web=False))
    assert outcome.plan.source_mode == "undetermined" and outcome.plan.clarification
    model.ainvoke.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("malformed", [False, True])
async def test_flight_date_clarification_stops_before_tools(malformed, caplog):
    """航班追问只调用一次。有效问题交给用户，格式错误时中止，两者均不执行后续工具。"""
    agent, model = build_agent([])
    parser = PydanticOutputParser(pydantic_object=RequestAnalysis)
    structured_call = model.with_structured_output.return_value.ainvoke
    question = "你想查询哪几天的航班？"
    options = ["今天", "未来三天", "未来一周"]

    async def respond(messages):
        """通过真实解析器重放航班追问，核对首次调用已携带完整字段定义。"""
        prompt = messages[0][1]
        assert json.loads(prompt.splitlines()[-1]) == RequestAnalysis.model_json_schema()
        if malformed:
            # 截图中的非法枚举和嵌套问题应由 Pydantic 拒绝，日志只能显示字段名。
            return parser.parse(json.dumps({
                "source_mode": "web", "skill_id": "flyai", "outline_action": "undetermined",
                "clarification": {"question": "原始问题占位", "options": options}}))
        return parser.parse(json.dumps({"source_mode": "undetermined", "clarification": question,
                                        "options": options, "skill_id": None}))

    structured_call.side_effect = respond
    skill, research, summary = AsyncMock(), AsyncMock(), AsyncMock()
    workflow = ConversationWorkflow(request_agent=agent, web_workflow=research, skill_agent=skill,
                                    file_workflow=AsyncMock(), summary_agent=summary)
    state = await workflow.run(thread_id="flight", question="总结一份杭州最近飞北京的航班列表")
    structured_call.assert_awaited_once()
    if malformed:
        assert state["status"] == "interrupted" and state["waiting_question"] is None
        assert state["analysis"]["error_code"] == "invalid_plan"
        assert "fields=['clarification', 'outline_action']" in caplog.text
    else:
        assert state["status"] == "awaiting_user"
        assert state["waiting_question"]["question"] == question
        assert state["waiting_question"]["options"] == options
    assert "原始问题占位" not in caplog.text
    skill.read_instructions.assert_not_awaited()
    research.run.assert_not_awaited()
    summary.summarize.assert_not_awaited()


def test_exam_ppt_empty_clarification_keeps_web_route():
    """用截图原始 JSON 验证解析和路由，最终汇总收到网页正文。"""
    async def replay():
        parser = PydanticOutputParser(pydantic_object=RequestAnalysis)
        raw_json = '{"source_mode":"web","topic_relation":"new","clarification":"","options":[]}'
        agent, model = build_agent([])
        structured_call = model.with_structured_output.return_value.ainvoke
        # 模型固定返回截图 JSON，执行项目使用的 Pydantic 解析器。
        structured_call.side_effect = lambda messages: parser.parse(raw_json)
        research = AsyncMock()
        research.run.return_value = {"report": None, "page_extractions": [{
            "candidate_id": "exam_guide", "points": [{
                "content": "备考可分为基础学习、专题练习和模拟演练。", "candidate_ids": ["exam_guide"]}]}]}
        summary = AsyncMock()
        summary.summarize.side_effect = lambda **kwargs: draft_from_material_points(kwargs["points"])
        workflow = ConversationWorkflow(request_agent=agent, web_workflow=research,
                                        file_workflow=AsyncMock(), summary_agent=summary)
        state = await workflow.run(thread_id="exam", access_permissions={"scopes": ["network:web-research"]}, question=(
            "给我介绍一下高级信息系统项目管理师软考的相关学习内容和计划安排，"
            "并且提炼出一些相关的重点展示，形成一个PPT"))
        assert state["status"] == "completed" and state["outline"]
        assert state["analysis"]["plan"]["topic_relation"] == "new"
        assert state["summary_inputs"][0]["references"][0]["kind"] == "web"
        research.run.assert_awaited_once()
        structured_call.assert_awaited_once()

    asyncio.run(replay())


def test_first_turn_user_text():
    """没有任何历史要点时可直接整理用户原文，排除模型虚构的摘录。"""
    agent, model = build_agent([RequestAnalysis(source_mode="existing",
                              user_quotes=["公司成立于2020年", "员工300名"])])
    summary = AsyncMock()
    summary.summarize.side_effect = lambda **kwargs: draft_from_material_points(kwargs["points"])
    research = AsyncMock()
    workflow = ConversationWorkflow(request_agent=agent, web_workflow=research,
                                    file_workflow=AsyncMock(), summary_agent=summary)
    state = asyncio.run(workflow.run(thread_id="company", question="做个PPT，公司成立于2020年", allow_web=False))
    assert state["outline"]["slides"][0]["bullets"][0]["content"] == "公司成立于2020年"
    assert len(state["summary_inputs"]) == 1
    assert state["summary_inputs"][0]["references"][0]["kind"] == "user"
    research.run.assert_not_awaited()
    model.ainvoke.assert_not_called()


def test_prior_outline_without_materials():
    """手工大纲只有正文时也能续编，引用仍标为大纲。"""
    async def replay():
        agent, _ = build_agent([RequestAnalysis(source_mode="existing")])
        summary = AsyncMock()
        summary.summarize.side_effect = lambda **kwargs: draft_from_material_points(kwargs["points"])
        workflow = ConversationWorkflow(request_agent=agent, web_workflow=AsyncMock(),
                                        file_workflow=AsyncMock(), summary_agent=summary)
        outline = {"title": "介绍", "slides": [{"title": "基本信息", "role": "content",
                   "bullets": [{"content": "总部在上海", "point_ids": ["manual:1"]}]}]}
        await workflow._graph.aupdate_state({"configurable": {"thread_id": "manual"}},
            {"question": "介绍", "status": "completed", "outline": outline, "waiting_question": None}, as_node="finalize")
        edited = await workflow.run(thread_id="edit", previous_task_id="manual", question="把标题改短")
        assert edited["summary_inputs"][0]["references"][0]["kind"] == "outline"
        assert "基本信息" in summary.summarize.await_args.kwargs["question"]

    asyncio.run(replay())
