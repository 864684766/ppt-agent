"""通过聊天入口使用的 run 方法重放澄清续轮，模型用预设计划替代。"""

import asyncio
from unittest.mock import AsyncMock

from models.materials.request_analysis import RequestAnalysis, RequestAnalysisResult
from workflows.materials.conversation_workflow.conversation_workflow import ConversationWorkflow


def test_chat_reply_keeps_clarification_and_outline():
    """验证底部聊天框的短答能接上待澄清的问题，并保留既有大纲。"""
    async def replay():
        """用预设的追问和答复驱动真实工作流，检查送给意图分析的上下文及最终状态。"""
        request_agent = AsyncMock()
        clarification = "指字面意义，还是情歌中的意象？"
        reply = "日落后进入暮光，天色逐渐变暗。"
        plans = [
            RequestAnalysis(source_mode="undetermined", clarification=clarification, options=["字面意义", "情歌意象"]),
            RequestAnalysis(source_mode="chat", reply=reply),
        ]
        request_agent.analyze.side_effect = [
            RequestAnalysisResult(status="completed", plan=plan, message="需求分析完成", error_code=None)
            for plan in plans
        ]
        workflow = ConversationWorkflow(request_agent=request_agent, web_workflow=AsyncMock(),
                                        file_workflow=AsyncMock(), summary_agent=AsyncMock())
        original_outline = {"title": "情歌的历史", "slides": []}
        # 先保存一份已完成的大纲，模拟用户在同一对话中转问其他话题。
        await workflow._graph.aupdate_state(
            {"configurable": {"thread_id": "outline"}},
            {"question": "介绍一下情歌的历史", "outline": original_outline,
             "status": "completed", "waiting_question": None},
            as_node="finalize",
        )
        pending = await workflow.run(thread_id="ask", previous_task_id="outline", question="什么时候天会黑")
        assert pending["waiting_question"]["options"] == ["字面意义", "情歌意象"]
        assert pending["waiting_question"]["question"] == clarification
        answered = await workflow.run(thread_id="answer", previous_task_id="ask", question="字面意义上的")
        # 读取意图分析最后一次实际接收的消息，验证工作流把原问题、追问、短答都传到了模型入口。
        message = request_agent.analyze.await_args.kwargs["message"]
        assert "什么时候天会黑" in message and clarification in message and "字面意义上的" in message
        assert "可选回答：字面意义、情歌意象" in message
        # 切换话题后，预设模型对笼统的行动请求提出追问，验证工作流停下来等待回答。
        request_agent.analyze.side_effect = [
            RequestAnalysisResult(status="completed", plan=plan, error_code=None, message="需求分析完成")
            for plan in (RequestAnalysis(source_mode="chat", reply="需要我把鸡和蛋的比较整理成一页吗？"),
                         RequestAnalysis(source_mode="undetermined", clarification="你想把鸡和蛋的比较做成一页大纲吗？"))
        ]
        await workflow.run(thread_id="egg", previous_task_id="answer", question="鸡和蛋谁在先")
        uncertain = await workflow.run(thread_id="confirm", previous_task_id="egg", question="你要做一下")
        assert uncertain["status"] == "awaiting_user" and uncertain["outline"] is None
        assert "鸡和蛋" in uncertain["waiting_question"]["question"]
        confirmation = request_agent.analyze.await_args.kwargs["message"]
        assert "用户：鸡和蛋谁在先" in confirmation and "助手：需要我把鸡和蛋的比较整理成一页吗？" in confirmation
        assert "本轮用户要求：你要做一下" in confirmation
        assert answered["status"] == "completed" and answered["message"] == reply
        assert answered["outline"] is None and answered["prior_outline"] == original_outline

    asyncio.run(replay())


def test_compare_before_user_chooses():
    """先返回比较和卡片，点击后让下一轮同时看到已讲的区别和选择。"""
    async def replay():
        comparison = "熊大是森林里的一只熊，光头强是人类，两者的身份和看待森林的角度不同。"
        plans = [
            RequestAnalysis(source_mode="chat", reply=comparison, clarification="想先了解谁？",
                            options=["熊大", "光头强"]),
            RequestAnalysis(source_mode="chat", reply="熊大是熊二的哥哥。"),
        ]
        agent = AsyncMock()
        agent.analyze.side_effect = [RequestAnalysisResult(status="completed", plan=plan,
                                     error_code=None, message="完成") for plan in plans]
        workflow = ConversationWorkflow(request_agent=agent, web_workflow=AsyncMock(),
                                        file_workflow=AsyncMock(), summary_agent=AsyncMock())
        pending = await workflow.run(thread_id="compare", question="对比一下熊大和光头强，然后告诉我区别，然后我来决定你先介绍谁")
        assert pending["status"] == "awaiting_user" and pending["message"] == comparison
        assert pending["waiting_question"]["options"] == ["熊大", "光头强"]
        # 卡片点击通过现有聊天入口提交，检查选择进入需求分析，并结束等待。
        selected = await workflow.run(thread_id="selected", previous_task_id="compare", question="熊大")
        context = agent.analyze.await_args.kwargs["message"]
        assert comparison in context and "用户回答：熊大" in context
        assert selected["status"] == "completed" and selected["message"] == plans[1].reply

    asyncio.run(replay())
