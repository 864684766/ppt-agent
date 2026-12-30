"""将网页研究的实际阶段和最终结果通过SSE发送给客户端。"""

import asyncio
import logging
from collections.abc import AsyncIterator
from uuid import uuid4

from fastapi import Request

from api.chat.chat_response_builder import build_chat_response
from api.transport.sse_encoder import encode_event
from diagnostics.operation_logging import operation_scope, safe_error_location
from domain.materials.outline_stream import outline_stream
from models.chat.chat_request import ChatSubmission
from workflows.materials.conversation_workflow.conversation_workflow import PreviousMaterialTaskNotFound
from workflows.materials.outline_preview import outline_preview
from models.materials.material_summary import MaterialInputPoint
from models.outlines.presentation_outline import PresentationOutline
from integrations.llm.reasoning_stream_handler import ReasoningStreamHandler
from workflows.web.research_progress import research_progress

logger = logging.getLogger(__name__)
_MESSAGES = {
    "analyze": "正在分析需求。", "file": "正在读取并提炼文件。",
    "search": "正在分析问题并搜索网页。", "review": "正在检查搜索候选。",
    "read_webpage": "正在读取网页。", "extract": "正在提炼网页要点。",
    # 仅提示内置文本读取与决策，不代表外部操作已启动。
    "skill": "正在根据技能说明判断下一步操作。",
    "summarize": "正在汇总并检查资料。",
}


async def stream_chat(request: Request, submission: ChatSubmission) -> AsyncIterator[str]:
    """消费一次研究任务并输出完整SSE帧；断连时取消任务并等待资源退出。"""
    # 权限按钮恢复原任务，普通消息始终开启新任务。任何自由输入都不能代替按钮授权。
    task_id = submission.previous_task_id if submission.permission_id and submission.previous_task_id else uuid4().hex
    queue: asyncio.Queue[tuple[str, dict]] = asyncio.Queue()

    def progress(stage: str) -> None:
        # 仅由业务选择固定阶段，不向客户端泄露模型正文或内部反馈。
        queue.put_nowait(("progress", {"task_id": task_id, "stage": stage, "message": _MESSAGES[stage]}))

    def publish_preview(outline: PresentationOutline, points: list[MaterialInputPoint]) -> None:
        queue.put_nowait(("outline_draft", {"task_id": task_id, "outline": outline.model_dump(mode="json"),
                                            "summary_inputs": [point.model_dump(mode="json") for point in points]}))
        logger.info("event=outline_draft_queued task_id=%s point_count=%d", task_id, len(points))

    def publish_streamed_outline(outline: PresentationOutline) -> None:
        """发送已解析的累计页面，编号已恢复为实际资料要点编号。"""
        queue.put_nowait(("outline_progress", {
            "task_id": task_id, "outline": outline.model_dump(mode="json"),
        }))

    async def execute() -> None:
        token = research_progress.set(progress)
        preview_token = outline_preview.set(publish_preview)
        stream_token = outline_stream.set(publish_streamed_outline)
        try:
            workflow = await request.app.state.material_agent_runtime.get_conversation_workflow()
            # 只为当前SSE请求注册回调；不影响并发请求，也不记录推理正文。
            callbacks = None
            if request.app.state.material_agent_runtime.show_thinking:
                callbacks = [ReasoningStreamHandler(lambda run_id, text: queue.put_nowait(
                    ("thinking", {"task_id": task_id, "run_id": run_id, "text": text})))]
            attachment = submission.attachment
            if submission.permission_id:
                try:
                    result = await workflow.answer(thread_id=task_id, question_id=submission.permission_id,
                                                   answer=submission.message, permission_only=True,
                                                   access_permissions=submission.access_permissions.model_dump())
                except ValueError:
                    await queue.put(("error", {"task_id": task_id, "code": "invalid_permission",
                                               "message": "授权已失效或选项不匹配，请检查最新卡片。"}))
                    return
            else:
                result = await workflow.run(thread_id=task_id, question=submission.message,
                    file_name=attachment.file_name if attachment else None,
                    file_content=attachment.content if attachment else None, callbacks=callbacks,
                    previous_task_id=submission.previous_task_id,
                    access_permissions=submission.access_permissions.model_dump())
            response = build_chat_response(submission=submission, task_id=task_id, result=result)
            await queue.put(("result", response.model_dump(mode="json")))
        except PreviousMaterialTaskNotFound:
            await queue.put(("error", {"task_id": task_id, "code": "previous_task_not_found",
                                       "message": "找不到可继续的上一轮任务，请确认编号或重新发起对话。"}))
        except Exception as error:
            logger.error("event=chat_stream_failed error_location=%s", safe_error_location(error))
            await queue.put(("error", {"task_id": task_id, "code": "research_failed", "message": "资料研究执行失败，请检查服务日志。"}))
        finally:
            outline_stream.reset(stream_token)
            outline_preview.reset(preview_token)
            research_progress.reset(token)

    with operation_scope(logger, "chat.stream"):
        logger.info("event=chat_task_started task_id=%s", task_id)
        task = asyncio.create_task(execute())
        try:
            yield encode_event("start", {"task_id": task_id})
            while True:
                try:
                    event, data = await asyncio.wait_for(queue.get(), timeout=15)
                except TimeoutError:
                    # SSE注释是心跳，不会被客户端当作业务事件。
                    yield ": heartbeat\n\n"
                    continue
                yield encode_event(event, data)
                if event in {"result", "error"}:
                    break
        finally:
            if not task.done():
                task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                logger.info("event=chat_stream_cancelled")
