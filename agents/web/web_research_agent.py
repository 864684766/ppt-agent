"""网页研究 Agent：搜索、检查候选及提炼网页正文。"""

import asyncio
import json
import logging
import re

from langchain_core.exceptions import OutputParserException
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage
from langchain_core.tools import BaseTool
from langchain_openai.chat_models.base import OpenAIAPIError, OpenAIConnectionError, OpenAITimeoutError
from openai import InternalServerError, LengthFinishReasonError
from pydantic import ValidationError

from diagnostics.operation_logging import log_operation, operation_scope
from models.web.research_contract import SearchPlan, SearchReview
from models.web.search_web_contract import WebSearchItem
from models.web.web_research_summary import WebFollowLink, WebPageExtraction, WebPageSelection, WebSummaryPoint

logger = logging.getLogger(__name__)

_PPT_TOPIC = re.compile(r"(?:请)?(?:帮我)?(?:做|制作)(?:一[个份])?关于([\w·《》、 ]{1,80}?)的\s*PPT[。！!]?\Z", re.I)


def _log_review_parse_failure(error: OutputParserException) -> None:
    """只记录已知结构字段和错误种类，模型填入的原值可能包含资料正文。"""
    cause = error.__cause__
    if isinstance(cause, ValidationError):
        fields = {*SearchReview.model_fields}
        for issue in cause.errors(include_input=False, include_context=False, include_url=False)[:5]:
            path = ".".join(str(key) for key in issue["loc"] if isinstance(key, int) or key in fields)
            logger.warning("event=review_schema_error field=%s kind=%s", path or "root", issue["type"])



class WebResearchAgent:
    """组织网页搜索、候选检查和正文提炼；模型与搜索工具由调用方持有。"""

    def __init__(self, *, model: BaseChatModel, search_tool: BaseTool, query_prompt: str,
                 review_prompt: str, page_prompt: str, page_retry_prompt: str) -> None:
        """注入工具与各步骤提示词；创建对象不调用模型或网络。"""
        self._model = model
        self._tool = search_tool
        self._planner = model.with_structured_output(SearchPlan, method="json_mode")
        self._reviewer = model.with_structured_output(SearchReview, method="json_mode")
        self._page_model = model.with_structured_output(WebPageSelection, method="json_mode")
        self._query_prompt, _, self._query_recovery_prompt = query_prompt.partition("## 搜索词格式恢复")
        self._review_prompt, _, self._selection_prompt = review_prompt.partition("## 候选编号恢复")
        self._page_prompt = page_prompt
        self._retry_prompt, _, self._quote_prompt = page_retry_prompt.partition("## 原文摘录恢复")

    @log_operation("agent.WebResearchAgent.search")
    async def search(self, *, question: str, feedback: str) -> tuple[str, list[WebSearchItem]]:
        """执行一轮查询，返回搜索词和本轮候选网页。

        Args:
            question: 用户原始主题与限制，例如要求资料来自哪一年。
            feedback: 检查Agent对上一轮的意见；首轮传空字符串即可。

        Returns:
            (搜索词, 候选列表)二元组。候选包含编号、标题、URL和摘要；
            摘要来自搜索引擎，不是已经读取和核实的网页正文。

        Raises:
            ValueError: 模型返回类型无效。
            ToolException: 搜索工具报告失败，交给外层工作流决定是否重试。
            模型、网络及输出解析的其他异常继续向上传递，不伪装成空结果。
        """
        # await等待异步模型返回；不会在这里调用search_web以外的工具。
        match = _PPT_TOPIC.fullmatch(question.strip()) if not feedback else None
        if match and (topic := match[1].strip()):
            logger.info("event=research_query_from_topic")
            query = topic
        else:
            query = await self._plan_query(question, feedback)
        result = await self._tool.ainvoke({"query": query, "max_results": 5})
        return query, result["items"]

    async def _plan_query(self, question: str, feedback: str) -> str:
        """规划复杂查询。格式错误重试一次，持续失败保留解析异常供工作流报告。"""
        messages = [("system", self._query_prompt), ("human", question + "\n上一轮反馈：" + (feedback or "无"))]
        try:
            plan = await self._planner.ainvoke(messages)
        except OutputParserException:
            logger.warning("event=research_query_format_retry")
            if not self._query_recovery_prompt.strip():
                plan = await self._planner.ainvoke(messages)
            else:
                reply = await self._model.ainvoke([("system", self._query_recovery_prompt), messages[1]])
                # 只接受显式标记的一行短搜索词，避免把解释或整段资料发送给搜索引擎。
                matches = re.findall(r"^搜索词[：:][ \t]*([^\r\n]+)$", reply.text.strip(), re.MULTILINE)
                if len(matches) != 1 or not 1 <= len(matches[0].strip()) <= 200:
                    raise OutputParserException("恢复结果未包含唯一的有效搜索词。") from None
                plan = SearchPlan(query=matches[0].strip())
        if not isinstance(plan, SearchPlan):
            raise ValueError("查询模型未返回有效的搜索词。")
        return plan.query

    @log_operation("agent.WebResearchAgent.review")
    async def review(self, *, question: str, candidates: list[WebSearchItem]) -> SearchReview:
        """筛选本轮候选并返回SearchReview。

        question是用户要求；candidates是search_web返回的本轮网页条目，
        其中编号用于关联结果。空列表直接返回空编号和反馈，不调用模型。
        SearchReview.relevant_ids仅为模型选择；外层还必须核对编号确实存在。
        模型输出格式解析失败时纠正重试一次；再次失败或其他异常向上传递。
        """
        if not candidates:
            return SearchReview(relevant_ids=[], feedback="本轮没有候选，请尝试其他搜索引擎或调整搜索词。")
        # 每批从 c1 重新编号。映射只属于本次调用，并发审查不同批次时不会串用来源。
        by_alias = {f"c{index}": item for index, item in enumerate(candidates, 1)}
        rows = [{"candidate_id": alias, "title": item["title"], "snippet": item["snippet"], "url": item["url"]}
                for alias, item in by_alias.items()]
        prompt = self._review_prompt + "\n用户要求：" + question + "\n候选数据：" + json.dumps(
            rows, ensure_ascii=False, separators=(",", ":"))
        try:
            logger.info("event=research_review_batch candidate_count=%d", len(candidates))
            result = await self._invoke_with_connection_retry(prompt, format_attempt=1)
        except OutputParserException:
            # 只重试输出格式，不记录模型原文；两次失败仍抛错，不能伪装为零结果。
            logger.warning("event=research_review_format_retry")
            if self._selection_prompt.strip():
                return await self._recover_selection(question, candidates)
            result = await self._invoke_with_connection_retry(
                prompt + '\n上次格式不正确。必须输出JSON对象：relevant_ids数组和feedback字符串。',
                format_attempt=2,
            )
        if not isinstance(result, SearchReview):
            raise ValueError("检查模型未返回有效的筛选结果。")
        # 按选择顺序还原真实编号，忽略未知编号，同一来源只保留一次。
        relevant_ids = list(dict.fromkeys(by_alias[alias]["candidate_id"]
                                          for alias in result.relevant_ids if alias in by_alias))
        return SearchReview(relevant_ids=relevant_ids, feedback=result.feedback)

    async def _recover_selection(self, question: str, candidates: list[WebSearchItem]) -> SearchReview:
        """格式恢复只选本批待阅读网页，短序号映射回真实编号。"""
        rows = [{"序号": index, "标题": item["title"], "摘要": item["snippet"], "网址": item["url"]}
                for index, item in enumerate(candidates, 1)]
        reply = await self._model.ainvoke([("system", self._selection_prompt),
            ("human", json.dumps({"用户要求": question, "候选": rows}, ensure_ascii=False))])
        selection = re.findall(r"^选择[：:]\s*([0-9]+(?:\s*[,，]\s*[0-9]+)*)[ \t]*$", reply.text.strip(), re.MULTILINE)
        if len(selection) != 1:
            raise OutputParserException("候选检查恢复结果无法解析。")
        indices = list(dict.fromkeys(int(item) for item in re.split("[,，]", selection[0])))
        if indices == [0]:
            indices = []
        if any(i < 1 or i > len(rows) for i in indices):
            raise OutputParserException("候选检查恢复编号越界。")
        return SearchReview(relevant_ids=[candidates[i - 1]["candidate_id"] for i in indices], feedback="")

    async def _invoke_with_connection_retry(self, prompt: str, *, format_attempt: int) -> SearchReview:
        """调用检查模型；连接中断时最多重试两次，最终失败保留原异常。

        只处理LangChain包装的OpenAIConnectionError；超时、认证失败、输出长度
        和解析错误由各自现有流程处理。重试仅重新请求本批检查，不重跑搜索或
        已完成批次。asyncio.sleep可被取消，日志不记录提示词和异常原文。
        """
        for retry in range(3):
            try:
                with operation_scope(logger, "agent.research_review_attempt"):
                    logger.info("event=research_review_attempt format_attempt=%d connection_attempt=%d input_chars=%d",
                                format_attempt, retry + 1, len(prompt))
                    try:
                        result = await self._reviewer.ainvoke(prompt)
                    except OutputParserException as error:
                        _log_review_parse_failure(error)
                        raise
                    if not isinstance(result, SearchReview):
                        raise ValueError("检查模型未返回有效的筛选结果。")
                    return result
            except OpenAIConnectionError:
                if retry == 2:
                    logger.warning("event=research_review_connection_retries_exhausted retry_count=%d", retry)
                    raise
                logger.warning("event=research_review_connection_retry retry=%d max_retries=2", retry + 1)
                await asyncio.sleep(retry + 1)
        raise RuntimeError("模型重试流程异常结束。")

    @log_operation("agent.WebResearchAgent.extract_page")
    async def extract_page(self, *, question: str, page: dict) -> WebPageExtraction:
        """按 question 提炼 page 中的当前分段或栏目，返回绑定本页编号的要点和链接。

        page 由网页工作流提供。输出格式异常时尝试原文摘录，恢复失败向工作流报告。
        """
        # 显式选取模型需要的字段，工具以后新增的统计项也不会自动进入提示词。
        # 栏目可以只有链接；后续正文分段无需重复发送空链接数组。
        model_page = {"title": page["title"], "text": page["text"]}
        if page["links"]:
            model_page["links"] = page["links"]
        prompt = self._page_prompt + "\n用户要求：" + question + "\n网页数据：" + json.dumps(model_page, ensure_ascii=False, separators=(",", ":"))
        try:
            try:
                result = await self._invoke_with_retry(prompt)
            except LengthFinishReasonError:
                logger.warning("event=research_page_extraction_length_retry")
                result = await self._invoke_with_retry(prompt + "\n" + self._retry_prompt)
        except OutputParserException:
            # 只恢复当前段，允许引用实际原句和本页链接，避免再次依赖 JSON。
            logger.warning("event=webpage_extraction_quote_retry segment=%s", page.get("segment_index"))
            return await self._extract_quotes(question, page)
        if not isinstance(result, WebPageSelection):
            raise ValueError("模型未返回有效的单页提炼结果。")
        page_id = page["candidate_id"]
        # 每次提炼只读一页，直接绑定该页编号；仅接受随本段实际提供的链接。
        links = {link["url"] for link in page["links"]}
        selected_urls = [url for url in dict.fromkeys(result.follow_links) if url in links][:10]
        return WebPageExtraction(
            points=[WebSummaryPoint(content=content, candidate_ids=[page_id]) for content in result.points],
            follow_links=[WebFollowLink(candidate_id=page_id, url=url) for url in selected_urls],
        )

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
