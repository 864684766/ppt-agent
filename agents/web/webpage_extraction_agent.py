"""逐页提炼网页正文及可跟进链接。"""

import json
import logging

from langchain_core.language_models import BaseChatModel
from langchain_core.exceptions import OutputParserException
from langchain_core.messages import BaseMessage
from langchain_openai.chat_models.base import OpenAIAPIError, OpenAIConnectionError, OpenAITimeoutError
from openai import InternalServerError, LengthFinishReasonError

from diagnostics.operation_logging import log_operation
from models.web.web_research_summary import WebFollowLink, WebPageExtraction, WebSummaryPoint

logger = logging.getLogger(__name__)


class WebpageExtractionAgent:
    """网页正文只传给单页提炼；跨页面汇总由独立Agent负责。"""

    def __init__(self, *, model: BaseChatModel, prompt: str, retry_prompt: str) -> None:
        """接收单页提炼和超限重试提示词；资源由调用方负责。"""
        self._model = model
        self._page_model = model.with_structured_output(WebPageExtraction, method="json_mode")
        self._prompt = prompt
        self._retry_prompt, _, self._quote_prompt = retry_prompt.partition("## 原文摘录恢复")

    @log_operation("agent.web_research_extract_page")
    async def extract_page(self, *, question: str, page: dict) -> WebPageExtraction:
        """提炼一篇网页；校验来源和后续链接确实来自本页。"""
        # 动态数据单独追加，不参与提示词模板替换。
        prompt = self._prompt + "\n用户要求：" + question + "\n网页数据：" + json.dumps(page, ensure_ascii=False)
        try:
            try:
                result = await self._invoke_with_retry(prompt)
            except LengthFinishReasonError:
                logger.warning("event=research_page_extraction_length_retry")
                result = await self._invoke_with_retry(prompt + "\n" + self._retry_prompt)
        except OutputParserException:
            # 只恢复当前段，允许引用实际原句和本页链接，避免再次依赖 JSON。
            logger.warning("event=webpage_extraction_quote_retry segment=%s", page.get("segment_index"))
            result = await self._extract_quotes(question, page)
        if not isinstance(result, WebPageExtraction):
            raise ValueError("模型未返回有效的单页提炼结果。")
        page_id = page["candidate_id"]
        if any(set(point.candidate_ids) != {page_id} for point in result.points):
            raise ValueError("单页要点引用了其他网页编号。")
        links = {link["url"] for link in page["links"]}
        result.follow_links = [item for item in result.follow_links
                               if item.candidate_id == page_id and item.url in links][:10]
        return result

    async def _extract_quotes(self, question: str, page: dict) -> WebPageExtraction:
        """读取逐行摘录，程序核对原文并绑定来源；无法核对时明确报告格式故障。"""
        rules = self._quote_prompt.strip()
        if not rules:
            raise OutputParserException("缺少分段原文摘录恢复提示。")
        reply = await self._model.ainvoke([("system", rules), ("human", json.dumps(
            {"question": question, "text": page["text"], "links": page["links"]}, ensure_ascii=False))])
        text = reply.text if isinstance(reply, BaseMessage) else ""
        if text.strip() == "无相关内容":
            return WebPageExtraction(points=[], follow_links=[])
        points, links = [], []
        allowed = {link["url"] for link in page["links"]}
        for line in dict.fromkeys(line.strip() for line in text.splitlines() if line.strip()):
            if line in allowed and len(links) < 10:
                links.append(WebFollowLink(candidate_id=page["candidate_id"], url=line))
            elif 4 <= len(line) <= 300 and line in page["text"] and len(points) < 3:
                points.append(WebSummaryPoint(content=line, candidate_ids=[page["candidate_id"]]))
        if not points and not links:
            raise OutputParserException("网页提炼格式错误，恢复结果也无法在本段核对。")
        return WebPageExtraction(points=points, follow_links=links)

    async def _invoke_with_retry(self, prompt: str) -> object:
        """模型连接或读取超时只重试当前分段一次；其他错误和取消继续传播。"""
        try:
            return await self._page_model.ainvoke(prompt)
        except (OpenAITimeoutError, OpenAIConnectionError, TimeoutError) as error:
            kind = "timeout" if isinstance(error, (OpenAITimeoutError, TimeoutError)) else "connection"
            logger.warning("event=webpage_extraction_retry reason=%s max_retries=1", kind)
            return await self._page_model.ainvoke(prompt)
        except OpenAIAPIError as error:
            # LangChain 将供应商的 5xx 包装成 OpenAIAPIError；仅对该错误重试当前分段。
            if not isinstance(error.__cause__, InternalServerError):
                raise
            logger.warning("event=webpage_extraction_retry reason=server_error max_retries=1")
            return await self._page_model.ainvoke(prompt)

