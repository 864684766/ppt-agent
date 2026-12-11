"""大纲编译、成品下载和真实页面预览。"""
import asyncio
from uuid import UUID

from typing import Annotated
from models.outlines.presentation_outline import OutlineSlide
from fastapi import Body, APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
import httpx

from api.transport.sse_encoder import encode_event
from api.presentations.feedback_submission import FEEDBACK_BODY, read_production_submission
from api.presentations.production_runtime import production_agent, build_operation, workspace_intent
from models.presentations.production_task import AppendPageRequest, ProductionTask, WorkspaceIntent
from models.chat.chat_request import ChatRequest
from config.settings import PROJECT_ROOT, Settings
from domain.templates.presentation_pdf_converter_contract import PresentationConversionError
from integrations.templates.gotenberg_converter import GotenbergPdfConverter
from models.presentations.presentation_build_request import PresentationBuildRequest, PresentationBuildResponse

router = APIRouter(prefix="/presentations", tags=["演示文稿"])
# 成品按编号保存在此目录；任务编号与最终成品编号是不同的标识。
_directory = PROJECT_ROOT / "data" / "generated_presentations"


def _file(artifact_id: UUID):
    """根据成品编号找到本地 PPTX；不存在时返回 HTTP 404。"""
    path = _directory / f"{artifact_id}.pptx"
    if not path.is_file():
        raise HTTPException(404, detail={"message": "找不到这份演示文稿。"})
    return path


@router.post("/tasks", response_model=ProductionTask, status_code=202)
async def submit_build(body: PresentationBuildRequest, request: Request):
    """接收模板和大纲，提交后台制作任务并立即返回任务状态及编号。"""
    # build_operation 创建待执行函数；submit 启动后台任务，不等待 PPT 制作完成。
    return request.app.state.production_jobs.submit(build_operation(body))


@router.get("/tasks/{task_id}", response_model=ProductionTask)
async def task_status(task_id: UUID, request: Request):
    """按任务编号查询当前状态；任务不存在时由任务管理器报告错误。"""
    return request.app.state.production_jobs.get(task_id)


@router.get("/tasks/{task_id}/events", response_class=StreamingResponse,
            responses={200: {"content": {"text/event-stream": {}}, "description": "task 事件携带当前 ProductionTask 快照。"}})
async def task_events(task_id: UUID, request: Request):
    """首次连接和重连都发送最新状态，等待回答或任务结束时关闭本次流。"""
    jobs = request.app.state.production_jobs
    jobs.get(task_id)  # 开始发送 SSE 响应前返回不存在的任务错误。

    async def events():
        # 每次订阅拥有独立队列，队列先收到当前状态，随后接收该任务的更新。
        async with jobs.subscribe(task_id) as updates:
            while True:
                try:
                    # 最多等待 15 秒取得下一条状态；等待期间后台任务可以继续执行。
                    snapshot = await asyncio.wait_for(updates.get(), timeout=15)
                except TimeoutError:
                    # 无更新时发送 SSE 注释作为心跳，然后继续等待，不重新启动制作任务。
                    yield ": heartbeat\n\n"
                    continue
                # 将快照转成 JSON 可编码的字典，再包装成名为 task 的 SSE 事件。
                yield encode_event("task", snapshot.model_dump(mode="json"))
                # 等待用户回答或结束时关闭本次流；需要后续状态时客户端可重新订阅。
                if snapshot.status != "running":
                    return

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.delete("/tasks/{task_id}", response_model=ProductionTask)
async def cancel_task(task_id: UUID, request: Request):
    """请求取消指定后台任务，并返回任务管理器给出的当前状态。"""
    return request.app.state.production_jobs.cancel(task_id)


@router.post("/tasks/{task_id}/answer", openapi_extra=FEEDBACK_BODY, response_model=ProductionTask)
async def answer_task(task_id: UUID, request: Request):
    """解析用户对暂停任务的回答及可选参考附件，交给任务管理器继续处理。"""
    body = await read_production_submission(request)
    # 有参考资料时传完整提交对象；否则只传文字，兼容纯文字回答。
    return request.app.state.production_jobs.answer(task_id, body if body.reference else body.instruction)


@router.post("", response_model=PresentationBuildResponse, status_code=201)
async def build_presentation(body: PresentationBuildRequest, request: Request):
    """兼容同步等待入口。需澄清时返回任务编号，客户端可订阅制作进度。"""
    jobs = request.app.state.production_jobs
    # 与异步入口一样先提交后台任务；这里继续等待状态变化。
    task = jobs.submit(build_operation(body))
    async with jobs.subscribe(task.task_id) as updates:
        while task.status == "running":
            task = await updates.get()
    if task.status != "completed":
        # 等待用户回答返回 409，其余非完成状态返回 502；响应中保留任务编号。
        raise HTTPException(409 if task.status == "awaiting_user" else 502,
                            detail={"task_id":str(task.task_id),"message":task.message})
    return PresentationBuildResponse(artifact_id=task.artifact_id,slide_count=task.slide_count)


@router.post("/{artifact_id}/message-intent", response_model=WorkspaceIntent)
async def message_intent(artifact_id: UUID, body: ChatRequest):
    """分类当前消息，附件仍由随后接收消息的业务接口处理。"""
    _file(artifact_id)  # 先确认成品存在；意图分析只接收本轮文字。
    return await workspace_intent(body.message)


@router.post("/{artifact_id}/feedback", openapi_extra=FEEDBACK_BODY, response_model=ProductionTask, status_code=202)
async def revise(artifact_id: UUID, request: Request):
    """接收对已有成品的修改要求，提交后台任务并返回任务状态。"""
    source = _file(artifact_id)
    body = await read_production_submission(request)
    async def operation(agent):
        # 附件作为参考资料保存；文字指令交给制作 Agent 解析和执行。
        agent.reference = body.reference
        return await agent.revise(source, body.instruction)
    return _submit_revision(request, artifact_id, operation)


def _submit_revision(request, artifact_id, operation):
    """把针对成品的 operation 包装成后台任务，关联原成品和新增大纲页。"""
    added = []
    async def run(folder, progress, ask):
        # 每个任务在独立的 Agent 上下文中执行；退出时释放其客户端资源。
        async with production_agent(folder, progress, ask) as agent:
            result = await operation(agent)
            # 保留本次实际新增的大纲页，供任务管理器在完成后处理。
            added.extend(agent.appended_slides)
            return result
    return request.app.state.production_jobs.submit(run, parent=artifact_id, appended_slides=added)


@router.post("/{artifact_id}/pages", response_model=ProductionTask, status_code=202)
async def append_page(artifact_id: UUID, body: AppendPageRequest, request: Request):
    """向已有成品追加一页标题和正文，立即返回后台任务状态。"""
    source = _file(artifact_id)
    # lambda 创建一个接收 Agent 的短函数；实际追加发生在后台任务执行时。
    return _submit_revision(request, artifact_id, lambda agent: agent.append(source, body.title, body.body))


@router.post("/{artifact_id}/outline-pages", response_model=ProductionTask, status_code=202)
async def append_outline_pages(artifact_id: UUID, request: Request,
        slides: Annotated[list[OutlineSlide], Body(min_length=1, max_length=50, description="按大纲顺序同步的新增正文页。")]):
    """把已确认的正文大纲页提交为追加任务；每次接收 1 至 50 页。"""
    source = _file(artifact_id)
    if any(slide.role != "content" for slide in slides):
        raise HTTPException(422, detail={"message": "仅支持追加正文页。"})
    return _submit_revision(request, artifact_id, lambda agent: agent.append_outline_pages(source, slides))


@router.get("/{artifact_id}/download")
def download_presentation(artifact_id: UUID) -> FileResponse:
    """下载已生成的可编辑 PowerPoint 文件。"""
    return FileResponse(_file(artifact_id), filename=f"{artifact_id}.pptx",
                        media_type="application/vnd.openxmlformats-officedocument.presentationml.presentation")


@router.get("/{artifact_id}/preview")
async def preview_presentation(artifact_id: UUID) -> Response:
    """把同一份成品转换为 PDF 供浏览器逐页查看。"""
    # 在线程中读取成品字节，再调用 Gotenberg 将 PPTX 转成 PDF。
    content = await asyncio.to_thread(_file(artifact_id).read_bytes)
    settings = Settings()
    async with httpx.AsyncClient() as client:
        try:
            converter = GotenbergPdfConverter(client=client, base_url=settings.gotenberg_base_url,
                                              timeout_seconds=settings.gotenberg_timeout_seconds)
            pdf = await converter.convert(pptx_bytes=content, file_name="presentation.pptx")
        except ValueError:
            raise HTTPException(503, detail={"message": "请配置 GOTENBERG_BASE_URL 后重试预览。成品仍可下载。"}) from None
        except PresentationConversionError as error:
            raise HTTPException(502, detail={"message": str(error)}) from None
    # 返回的是整份成品的 PDF 预览，并非制作过程中逐页产生的事件。
    return Response(pdf, media_type="application/pdf")
