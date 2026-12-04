"""文件资料读取与提炼的执行边界。"""

import logging

from agents.materials.file_extraction_agent import FileExtractionAgent
from diagnostics.operation_logging import safe_error_location
from models.materials.material_collection_state import MaterialCollectionState
from workflows.web.research_progress import notify_progress

logger = logging.getLogger(__name__)


class MaterialCollectionWorkflow:
    """执行文件提炼并转换结果；不决定是否搜索网页或分析用户意图。"""

    def __init__(self, *, file_agent: FileExtractionAgent) -> None:
        """借用已创建的文件 Agent，模型和文件资源仍由调用方管理。"""
        self._file_agent = file_agent

    async def collect(self, state: MaterialCollectionState) -> dict:
        """处理本轮附件，返回供上层图合并的结果；没有附件时不调用 Agent。"""
        file_name = state["file_name"]
        if file_name is None:
            return {}
        notify_progress("file")
        try:
            result = await self._file_agent.extract_file(
                question=state["question"], file_name=file_name, content=state["file_content"] or b"",
            )
            return {"file": result.model_dump(mode="json"), "file_content": None}
        except Exception as error:
            logger.error("event=material_file_failed error_location=%s", safe_error_location(error))
            return {"status": "interrupted", "message": "文件提炼失败，请检查日志。", "file_content": None}
