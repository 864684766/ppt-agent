"""按原文顺序分段提炼网页，控制并发及失败后的已完成结果。"""

import asyncio
import logging
from langchain_text_splitters import RecursiveCharacterTextSplitter
from langchain_core.exceptions import OutputParserException
from langchain_openai.chat_models.base import OpenAIAPIError, OpenAIConnectionError, OpenAITimeoutError
from diagnostics.operation_logging import safe_error_location
from domain.web.research_agents_contract import WebResearchAgentContract
from domain.materials.material_summary_inputs import web_summary_points
from models.web.web_research_summary import WebFollowLink, WebPageExtraction, WebSummaryPoint
from workflows.materials.outline_preview import outline_preview, publish_outline_preview

logger = logging.getLogger(__name__)


class PartialPageExtractionError(Exception):
    """网页某分段失败时携带已完成要点；不把部分内容视为整页完成。"""

    def __init__(self, *, extraction: WebPageExtraction, kind: str) -> None:
        """保存已完成的 extraction 和安全错误类别 kind，供工作流构造部分结果。"""
        super().__init__("网页分段提炼未完成。")
        self.extraction = extraction
        self.kind = kind


async def extract_page_chunks(*, web_agent: WebResearchAgentContract, extraction_concurrency: int, question: str, candidate_id: str, page: dict) -> WebPageExtraction:
    """按自然边界分段并交给网页 Agent 提炼，返回要点与跟进链接。

    web_agent 接收每个分段，extraction_concurrency 限制并发数。question 是
    用户需求，candidate_id 标识当前网页，page 包含正文及页面元数据。
    只有首段携带链接。分段失败时抛 PartialPageExtractionError 并保留已完成结果；
    调用方取消时会取消子任务并继续传播取消。
    """
    points: list[WebSummaryPoint] = []
    links: list[WebFollowLink] = []
    text = page["text"]
    # 按段落、换行、句末标点逐级切分；仍按字符计数，每段最多 3000 字符。
    # 保留分隔符及边界空白，拼接所有分段可还原原文，不产生重叠或遗漏。
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=3000, chunk_overlap=0, keep_separator="end", strip_whitespace=False,
        separators=["\n\n", "\n", "。", "！", "？", ". ", " ", ""],
    )
    segments = splitter.split_text(text)
    total_chunks = len(segments)
    preview_sent = False

    async def extract(segment_index: int) -> WebPageExtraction:
        # 内层异步函数共享外层标记，用于控制当前网页只发一次预览。
        """参数：segment_index：当前分段在原文中的零起始位置。"""
        nonlocal preview_sent
        part_text = segments[segment_index]
        # 每段沿用页面元数据和来源编号；仅首段携带链接，避免重复选择同一批链接。
        chunk = {**page, "candidate_id": candidate_id, "text": part_text, "returned_chars": len(part_text),
                 "segment_index": segment_index + 1, "segment_count": total_chunks,
                 "links": page["links"] if segment_index == 0 else []}
        part = await web_agent.extract_page(question=question, page=chunk)
        # 分段返回即可发送，完成的结果随后按原文顺序合并。
        # 从检查到发布之间没有 await，同页并发分段只会发出一次预览。
        if part.points and not preview_sent and outline_preview.get() is not None:
            items = web_summary_points(extractions=[{"candidate_id": candidate_id,
                "points": [p.model_dump() for p in part.points[:8]]}])
            # 单段临时编号与全页最终编号区分，避免乱序完成时错误引用。
            for item in items:
                item.point_id = f"preview:{chunk['segment_index']}:{item.point_id}"
            publish_outline_preview(items)
            preview_sent = True
            logger.info("event=web_segment_preview segment=%d total=%d point_count=%d",
                        chunk["segment_index"], total_chunks, len(items))
        return part

    # 每个任务关联原文序号。最先完成的任务释放一个位置后，立即启动下一段。
    pending: dict[asyncio.Task, int] = {}
    completed: dict[int, WebPageExtraction] = {}
    next_index = 0
    failure: tuple[int, Exception] | None = None
    try:
        while next_index < min(total_chunks, extraction_concurrency):
            task = asyncio.create_task(extract(next_index))
            pending[task] = next_index
            next_index += 1

        while pending:
            finished, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            # 同一轮先检查所有已完成任务，发现失败时不再启动新分段。
            for task in finished:
                index = pending.pop(task)
                try:
                    completed[index] = task.result()
                except Exception as error:
                    if failure is None or index < failure[0]:
                        failure = (index, error)
            # 已启动的任务继续收集，避免丢失成功结果；尚未启动的任务不再执行。
            while failure is None and next_index < total_chunks and len(pending) < extraction_concurrency:
                task = asyncio.create_task(extract(next_index))
                pending[task] = next_index
                next_index += 1
    finally:
        # 外部取消或其他异常时，关闭所有子任务，防止模型请求继续在后台运行。
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    # 任务完成顺序可能不同，输出时按分段在原文中的顺序合并。
    for index in sorted(completed):
        points.extend(completed[index].points)
        links.extend(completed[index].follow_links)
    if failure:
        index, error = failure
        kind = segment_failure_kind(error)
        logger.warning("event=webpage_segment_incomplete segment=%d total=%d reason=%s error_location=%s",
                       index + 1, total_chunks, kind, safe_error_location(error))
        raise PartialPageExtractionError(
            extraction=WebPageExtraction(points=points, follow_links=links), kind=kind,
        ) from error
    return WebPageExtraction(points=points, follow_links=links)


def segment_failure_kind(error: Exception) -> str:
    """将分段异常转换为安全分类；保留原先的判断顺序。

    参数：error：待分类的异常，不作为原文写入公开结果。
    """
    if isinstance(error, OpenAIConnectionError):
        return "model_connection"
    if isinstance(error, (OpenAITimeoutError, TimeoutError)):
        return "model_timeout"
    if isinstance(error, OpenAIAPIError):
        return "model_service_error"
    if isinstance(error, OutputParserException):
        return "page_format"
    return "execution_failed"

