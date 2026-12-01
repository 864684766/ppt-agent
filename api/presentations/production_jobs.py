"""单进程任务登记。工具只写任务私有目录，只有检查成功后原子发布文件。"""
import asyncio
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

from fastapi import HTTPException
from domain.presentations.presentation_quality_error import PresentationQualityError
from diagnostics.operation_logging import log_operation, safe_error_location
from models.presentations.production_task import ProductionTask

logger = logging.getLogger(__name__)


class ProductionJobs:
    def __init__(self, directory: Path):
        self.directory = directory
        self.tasks: dict[UUID, ProductionTask] = {}
        self.workers: dict[UUID, asyncio.Task] = {}
        self.answers: dict[UUID, asyncio.Future] = {}

        self._listeners: dict[UUID, set[asyncio.Queue[ProductionTask]]] = {}

    @asynccontextmanager
    async def subscribe(self, task_id: UUID) -> AsyncIterator[asyncio.Queue[ProductionTask]]:
        """订阅和首份快照在同一事件循环步骤完成；断开时只释放该订阅。"""
        task = self.get(task_id)
        queue: asyncio.Queue[ProductionTask] = asyncio.Queue(maxsize=32)
        listeners = self._listeners.setdefault(task_id, set())
        listeners.add(queue)
        queue.put_nowait(task.model_copy())
        try:
            yield queue
        finally:
            listeners.remove(queue)
            if not listeners:
                self._listeners.pop(task_id, None)

    def _publish(self, task: ProductionTask) -> None:
        for queue in self._listeners.get(task.task_id, ()):
            # 慢连接优先接收新状态，内存开销有界。
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(task.model_copy())

    def get(self, task_id):
        if task_id not in self.tasks:
            raise HTTPException(404, detail={"message": "找不到该制作任务。"})
        return self.tasks[task_id]

    def submit(self, operation, parent=None, *, appended_slides=None):
        task = ProductionTask(task_id=uuid4(), status="running", message="已接收", parent_id=parent)
        self.tasks[task.task_id] = task
        worker = asyncio.create_task(self._run(task, operation, appended_slides))
        self.workers[task.task_id] = worker
        worker.add_done_callback(lambda _: self.workers.pop(task.task_id, None))
        return task

    @log_operation("presentation.job")
    async def _run(self, task, operation, appended_slides):
        def progress(message):
            if task.status == "cancelled":
                raise asyncio.CancelledError
            task.message = message
            self._publish(task)
            logger.info("event=presentation_progress task_id=%s stage=%s", task.task_id, message)

        async def ask(question):
            progress("等待补充说明")
            task.status, task.message = "awaiting_user", question
            future = asyncio.get_running_loop().create_future()
            self.answers[task.task_id] = future
            self._publish(task)
            try:
                answer = await future
            finally:
                self.answers.pop(task.task_id, None)
            progress("已收到说明")
            task.status = "running"
            return answer

        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=self.directory) as folder:
                path, count = await operation(Path(folder), progress, ask)
                progress("保存新版本")
                artifact = uuid4()
                os.replace(path, self.directory / f"{artifact}.pptx")
                task.appended_slides = list(appended_slides or [])
                task.artifact_id, task.slide_count = artifact, count
                task.status, task.message = "completed", "已生成并检查新版本。"
        except asyncio.CancelledError:
            task.status, task.message = "cancelled", "已取消。"
            raise
        except Exception as error:
            if task.status == "cancelled":
                raise asyncio.CancelledError from None
            logger.error("event=presentation_job_failed task_id=%s location=%s", task.task_id, safe_error_location(error))
            detail = getattr(error, "detail", None)
            task.status = "failed"
            task.message = detail.get("message", "制作失败。") if isinstance(detail, dict) else f"{task.message}阶段失败，请重试或查看服务日志。"
            if isinstance(error, PresentationQualityError):
                task.message = str(error)
            logger.info("event=presentation_terminal task_id=%s status=failed",task.task_id)

        finally:
            self._publish(task)

    def cancel(self, task_id):
        task = self.get(task_id)
        if task.status in {"running","awaiting_user"}:
            task.status, task.message = "cancelled", "已取消。"
            self._publish(task)
            # 工作线程可能仍持有文件，待其返回后在阶段边界清理临时目录。
            future = self.answers.get(task_id)
            if future and not future.done():
                future.cancel()
        return task

    def answer(self, task_id, message):
        task = self.get(task_id)
        future = self.answers.get(task_id)
        if task.status != "awaiting_user" or not future or future.done():
            raise HTTPException(409, detail={"message":"此任务当前没有待回答的问题。"})
        task.status, task.message = "running", "已收到说明"
        self._publish(task)
        future.set_result(message)
        return task

    async def close(self):
        for key in list(self.workers):
            self.cancel(key)
        await asyncio.gather(*list(self.workers.values()), return_exceptions=True)
