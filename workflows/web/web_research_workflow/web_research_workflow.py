"""LangGraph调度网页研究Agent，累积候选直到达到目标或尝试次数耗尽。"""

from workflows.web.web_research_workflow.research_routes import _next, _after_fetch, _after_summary, _after_finalize

import asyncio
import logging
from hashlib import sha256
from typing import Any, Literal, cast
from uuid import uuid4

from langchain_core.tools import BaseTool, ToolException
from langchain_core.exceptions import OutputParserException
from langchain_core.runnables import RunnableConfig
from langchain_core.callbacks import BaseCallbackHandler
from langchain_openai.chat_models.base import OpenAIAPIError, OpenAIConnectionError, OpenAITimeoutError
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command
from openai import LengthFinishReasonError

from diagnostics.operation_logging import log_operation, safe_error_location
from domain.web.research_agents_contract import WebResearchAgentContract
from domain.web.research_candidate_merge import merge_research_candidates
from domain.web.research_outcome import finalize_research
from domain.web.research_decision import apply_research_decision
from domain.web.research_follow_links import select_followup_candidates
from domain.web.provided_web_addresses import provided_web_candidates
from models.web.research_contract import ResearchState
from models.web.web_research_summary import WebFollowLink, WebPageExtraction, WebResearchSummary, WebSummaryPoint
from agents.materials.material_summary_agent import MaterialSummaryAgent
from domain.materials.material_summary_inputs import web_summary_points
from domain.web.research_summary_mapping import to_web_research_summary
from models.interaction.user_question import UserQuestion
from workflows.interaction.ask_user import ask_user
from workflows.web.web_research_workflow.page_extraction import extract_page_chunks, PartialPageExtractionError
from workflows.web.research_progress import notify_progress


logger = logging.getLogger(__name__)


class WebResearchWorkflow:
    """用LangGraph编排网页Agent的搜索、检查和提炼，按目标收集候选。

    每次run创建新的ResearchState；图中节点接收状态、返回需要更新的字段。
    本类不读取环境变量、不创建模型或连接，也不负责关闭外层资源。
    搜索后逐页读取正式候选并整理正文；已由对话资料流程调用，不验证事实。
    """

    def __init__(self, *, web_agent: WebResearchAgentContract,
                 fetch_tool: BaseTool,
                 material_summary_agent: MaterialSummaryAgent,
                 target_count: int = 5, max_attempts: int = 6, max_pages: int = 15,
                 extraction_concurrency: int = 1) -> None:
        """创建图但不运行；调用run才会请求模型或搜索服务。

        Args:
            web_agent: 提供搜索、候选检查和单页提炼方法的网页研究Agent。
            fetch_tool: 已由宿主绑定网页读取器的工具；网络资源由宿主管理。
            target_count、max_attempts、max_pages: 宿主注入的默认目标和上限；run传值可覆盖。
            extraction_concurrency: 同一网页最多同时提炼的分段数，默认逐段处理。
        """
        if not 1 <= extraction_concurrency <= 3:
            raise ValueError("网页提炼并发数须为1至3。")
        self._web_agent = web_agent
        self._fetch_tool = fetch_tool
        self._material_summary_agent = material_summary_agent
        self._target_count = target_count
        self._max_attempts = max_attempts
        self._max_pages = max_pages
        self._extraction_concurrency = extraction_concurrency
        # StateGraph像一张执行路线图：State定义节点之间共享哪些字段。
        # add_node注册步骤，add_edge连接固定路线；条件边决定循环或结束。
        graph = StateGraph(ResearchState)
        graph.add_node("query", self._query)
        graph.add_node("review", self._review)
        graph.add_node("fetch", self._fetch)
        graph.add_node("summarize", self._summarize)
        graph.add_node("finalize", self._finalize)
        graph.add_node("ask", self._ask)
        # 用户已提供网址时直接读取候选；没有候选时先生成搜索词。
        graph.add_conditional_edges(START, lambda state: "fetch" if state["accepted"] else "query")
        graph.add_edge("query", "review")
        # 路由函数直接返回目标节点名或END；无需额外的路径映射。
        graph.add_conditional_edges("review", _next)
        graph.add_conditional_edges("fetch", _after_fetch)
        graph.add_conditional_edges("summarize", _after_summary)
        graph.add_conditional_edges("finalize", _after_finalize)
        graph.add_edge("ask", END)
        # compile将路线图编译为可调用对象；此时不会运行节点。
        # 检查点保存在这个工作流实例的内存中。节点成功结束后，LangGraph
        # 保存状态和下一节点；实例销毁或进程退出后无法再恢复。
        self._checkpointer = InMemorySaver()
        self._graph = graph.compile(checkpointer=self._checkpointer)

    async def _query(self, state: ResearchState) -> dict[str, Any]:
        """执行图中的查询节点，返回需要更新到ResearchState的字段。

        state是当前图状态；返回字典只包含本节点修改的字段，LangGraph会
        合并到状态。每轮都使用宿主注入的同一个搜索工具。
        搜索工具抛ToolException时记录失败并继续；其他故障交给图运行边界处理。
        """
        notify_progress("search")
        logger.info("event=research_search attempt=%d", state["attempt"] + 1)
        try:
            query, candidates = await self._web_agent.search(
                question=state["question"], feedback=state["feedback"],
            )
        except ToolException:
            return {"attempt": state["attempt"] + 1, "query": "", "candidates": [], "review_batches": [],
                    "failed_attempts": state["failed_attempts"] + 1,
                    "feedback": "上次搜索调用失败，请重新尝试。"}
        # 聊天搜索每轮最多五条候选，先整批检查，便于模型比较不同子主题。
        # 输出超限时检查节点仍可二分。独立网页研究保留原有两条一批。
        batch_size = 5 if state["defer_user_question"] else 2
        batches = [candidates[index:index + batch_size] for index in range(0, len(candidates), batch_size)]
        return {"attempt": state["attempt"] + 1, "query": query, "candidates": candidates, "review_batches": batches}

    async def _review(self, state: ResearchState) -> dict[str, Any]:
        """执行图中的检查节点，返回已合并候选和下一轮反馈。

        state.candidates来自本轮搜索；review输出编号后，仅保留本轮实际存在
        的编号。按完整URL去重：同一URL重复出现时只保留一条并记录发现策略。
        不比较网页正文；不同URL指向同一篇转载文章时仍可能被当成不同候选。
        """
        notify_progress("review")
        if not state["review_batches"]:
            return {"feedback": "本轮没有候选或搜索失败，请调整搜索词后重试。"}
        # 节点每次只处理队首一批；返回后LangGraph会保存状态和下一节点。
        batch, remaining = state["review_batches"][0], state["review_batches"][1:]
        try:
            review = await self._web_agent.review(question=state["question"], candidates=batch)
        except (OpenAITimeoutError, TimeoutError):
            # 当前批次及后续批次均尚未完成；按编号去重，不能误称不相关。
            pending = {item["candidate_id"]: item for group in state["review_batches"] for item in group}
            logger.warning("event=research_review_timeout unfinished_count=%d", len(pending))
            return {"review_timeout_candidates": list(pending.values()), "review_batches": []}
        except LengthFinishReasonError:
            if len(batch) > 1:
                # 二分后先检查左半，再检查右半；每次拆分都会减少批次大小。
                middle = len(batch) // 2
                logger.warning("event=research_review_split batch_size=%d", len(batch))
                return {"review_batches": [batch[:middle], batch[middle:], *remaining]}
            # 单条仍超限时跳过这次检查并明确记录，不能归类成不相关。
            item = batch[0]
            unreviewed = [x for x in state["unreviewed"] if x["url"] != item["url"]]
            logger.warning("event=research_review_unfinished count=1")
            return {"review_batches": remaining, "unreviewed": [*unreviewed, item]}
        # 按URL合并每轮候选，避免重复计数。
        accepted = merge_research_candidates(
            accepted=state["accepted"],
            candidates=batch, review=review, strategy="server_default",
        )
        # 本次成功检查过的URL不再属于未检查；即使模型判断为无关也已检查。
        checked_urls = {item["url"] for item in batch}
        unreviewed = [item for item in state["unreviewed"] if item["url"] not in checked_urls]
        logger.info("event=research_review accepted_count=%d attempt=%d", len(accepted), state["attempt"])
        # 只保留简短反馈供下轮搜索。
        return {"accepted": accepted, "feedback": review.feedback[:300],
                "review_batches": remaining, "unreviewed": unreviewed}


    async def _fetch(self, state: ResearchState) -> dict[str, Any]:
        """读取并提炼当前候选，返回需要合并到图状态的字段。

        read_index指向下一条待读候选；网页成功、读取失败或重复时会前移，
        分段提炼失败时则保留当前下标并标记中断。节点不把原始正文写入状态，
        只保存网页元数据、提炼要点和读取失败信息，供后续汇总与报告使用。
        """
        notify_progress("read_webpage")
        # accepted是待处理候选队列；下标由上一个节点或上次读取更新。
        candidate = state["accepted"][state["read_index"]]
        try:
            # ainvoke执行已注入的网页读取工具；max_chars限制返回的正文字符数。
            # 读取器本身的下载上限、超时和连接资源由外层配置与管理。
            page = await self._fetch_tool.ainvoke({"url": candidate["url"], "max_chars": 50000})
        except ToolException as error:
            # 可处理的读取失败占用一次读取名额；记录原因并前移，后续还能尝试其他候选。
            logger.warning("event=research_page_failed")
            failure = {"candidate_id": candidate["candidate_id"], "url": candidate["url"], "reason": str(error)}
            return {"read_index": state["read_index"] + 1, "read_failures": [*state["read_failures"], failure], "needs_summary": False}
        if not page["text"].strip():
            # 用户给的栏目入口可能只有文章链接。让同一 Agent 按问题挑选链接，
            # 此分支仅接收跟进地址，链接标题不能计作已读正文或有效来源。
            if "user_provided" in candidate["search_strategies"] and page["links"]:
                selection = await self._web_agent.extract_page(
                    question=state["question"], page={**page, "candidate_id": candidate["candidate_id"]})
                extra = select_followup_candidates(page=page, follow_links=selection.follow_links,
                                                   accepted=state["accepted"])
                if extra:
                    return {"read_index": state["read_index"] + 1, "accepted": [*state["accepted"], *extra],
                            "needs_summary": False}
            # 请求成功不代表提取到了正文：空正文按读取失败记录，不调用提炼模型。
            failure = {"candidate_id": candidate["candidate_id"], "url": candidate["url"], "reason": "网页未提取到正文。"}
            return {"read_index": state["read_index"] + 1, "read_failures": [*state["read_failures"], failure], "needs_summary": False}
        # 只保存正文指纹用于精确去重，不把原文写入图状态或检查点。
        digest = sha256(page["text"].encode("utf-8")).hexdigest()
        # 最终地址相同或本次返回的正文完全相同时跳过，避免重复提炼和重复计数。
        # 指纹只比较本次返回文本，不判断措辞不同的网页是否语义重复。
        if any(old["final_url"] == page["final_url"] or old["text_hash"] == digest for old in state["pages"]):
            logger.info("event=research_page_duplicate")
            return {"read_index": state["read_index"] + 1, "needs_summary": False}
        # 此模型调用只接收当前网页；成功后只保存提炼要点和必要的网页元数据。
        notify_progress("extract")
        # 元数据保留地址、标题、截断情况和读取统计，供去重、来源展示及报告使用。
        metadata = {key: page[key] for key in ("requested_url", "final_url", "title", "truncated",
                    "returned_chars", "extracted_chars", "fetched_at")}
        metadata.update(candidate_id=candidate["candidate_id"], text_hash=digest)
        try:
            extraction = await extract_page_chunks(web_agent=self._web_agent, extraction_concurrency=self._extraction_concurrency,
                                                   question=state["question"], candidate_id=candidate["candidate_id"], page=page)
        except PartialPageExtractionError as error:
            # 保存已完成分段并标记中断，后续不能将它们当成完整网页汇总。
            # 此处不前移read_index；失败类型由后续路由和报告说明。
            return {"pages": [*state["pages"], metadata], "page_extractions": [*state["page_extractions"], {
                "candidate_id": candidate["candidate_id"], "title": page["title"], "url": page["final_url"],
                "truncated": page["truncated"], "points": [point.model_dump() for point in error.extraction.points]}],
                "workflow_error_stage": "fetch", "workflow_error_kind": error.kind, "needs_summary": False}
        # 模型只建议可能跟进的链接；此处还会筛选同站链接并按URL去重，不立即读取。
        extra = select_followup_candidates(page=page, follow_links=extraction.follow_links,
                                           accepted=state["accepted"])
        logger.info("event=research_page_read count=%d truncated=%s points=%d", state["read_index"] + 1,
                    page["truncated"], len(extraction.points))
        if not extraction.points:
            logger.info("event=research_summary_skipped reason=no_new_points")
        # 返回新列表而不是修改传入状态；LangGraph用这些字段更新节点检查点。
        return {"read_index": state["read_index"] + 1, "pages": [*state["pages"], metadata],
                # 空要点不能改变累计汇总；仍保留页面、截断标记和跟进链接。
                "accepted": [*state["accepted"], *extra], "needs_summary": bool(extraction.points),
                "page_extractions": [*state["page_extractions"], {
                    "candidate_id": candidate["candidate_id"], "title": page["title"],
                    "url": page["final_url"], "truncated": page["truncated"],
                    "points": [point.model_dump() for point in extraction.points]}]}


    async def _summarize(self, state: ResearchState) -> dict[str, Any]:
        """根据累计单页要点判断充分性；绝不再次发送原网页正文。

        参数：state：当前工作流状态，包含前面节点写入的资料和路由结果。
        """
        notify_progress("summarize")
        try:
            # 将网页编号转换为通用要点引用；汇总结果再映射回网页编号。
            points = web_summary_points(extractions=state["page_extractions"])
            result = await self._material_summary_agent.summarize(question=state["question"], points=points)
            summary = to_web_research_summary(result, points)
        except LengthFinishReasonError:
            # 不覆盖上一次成功汇总或最新单页提炼；本次检查未完成，不判断资料是否充分。
            logger.warning("event=research_summary_length_interrupted page_count=%d", len(state["page_extractions"]))
            return {"summary_length_exceeded": True, "needs_summary": False}
        # 只统计实际被汇总要点引用的不同网页，数量不是来源可信度的证明。
        used = {candidate_id for point in summary.points for candidate_id in point.candidate_ids}
        # 问题也用于下一轮搜索方向；报告仍不展示这个内部反馈字符串。
        feedback = [*summary.gaps, *(issue.message for issue in summary.issues)]
        return {"summary": summary.model_dump(), "effective_count": len(used), "needs_summary": False,
                "feedback": "；".join(feedback)[:300]}


    @log_operation("workflow.WebResearchWorkflow.run")
    async def run(self, *, thread_id: str, question: str, target_count: int | None = None, max_attempts: int | None = None,
                  max_pages: int | None = None,
                  callbacks: list[BaseCallbackHandler] | None = None, defer_user_question: bool = False) -> ResearchState:
        """启动一次独立搜索任务并返回完整ResearchState。

        Args:
            thread_id: 调用方为本次任务创建的非空唯一编号；出错后用它恢复。
            question: 非空用户需求；会发送给模型，不应包含不应外传的内容。
            target_count: 希望得到的有效网页来源数量，1至20，默认5；不足时不会凑数。
            max_attempts: 搜索总轮数，范围1至20，默认6；每轮使用服务器默认搜索。
            max_pages: 最多读取网页次数（包含失败），范围1至50，默认15。
            callbacks: 本次任务的LangChain回调，可用于接收模型流；默认不注册。
            defer_user_question: 默认False，由本图汇总并在资料不足时询问。True时交出单页要点，由上层汇总和判断。

        Returns:
            ResearchState。accepted为去重后的候选，status为completed、awaiting_user
            、collected（上层汇总）、insufficient（上层判断且没有要点）或interrupted，message解释结果；attempt为总次数，failed_attempts
            为搜索工具失败次数。completed只代表数量达标，不代表网页内容可信。

        Raises:
            ValueError: 参数越界或问题为空。
            图执行异常转换为interrupted报告；参数错误和任务取消不转换为正常结果。
        """
        # None采用宿主注入的默认值；显式传值优先，不能用or替换，否则0会被误接受。
        target_count = self._target_count if target_count is None else target_count
        max_attempts = self._max_attempts if max_attempts is None else max_attempts
        max_pages = self._max_pages if max_pages is None else max_pages
        if not question.strip() or not 1 <= target_count <= 20 or not 1 <= max_attempts <= 20 or not 1 <= max_pages <= 50:
            raise ValueError("问题不能为空；目标数量和最大搜索次数必须为1至20。")
        if not thread_id or not thread_id.strip():
            raise ValueError("任务编号不能为空。")
        # 每轮最多5条候选：批次检查、拆分及搜索均计入图步数。
        # RunnableConfig是LangChain的配置类型，明确声明后编辑器能识别
        # configurable和recursion_limit分别允许字典与整数。
        config: RunnableConfig = {"configurable": {"thread_id": thread_id},
                                  "recursion_limit": max(25, max_attempts * 12 + max_pages * 2 + 4)}
        # 回调由本次调用方注入并传递给图内模型，不写入共享状态。
        if callbacks:
            config["callbacks"] = callbacks
        # 同一实例内不得覆盖已有任务；失败后应调用resume，而不是重新run。
        if (await self._graph.aget_state(config)).values:
            raise ValueError("任务编号已存在，请使用新编号或恢复原任务。")
        # 初始化一次任务所需的状态；这些字段不是持久化数据库或长期会话。
        supplied = provided_web_candidates(question)
        state: ResearchState = {
            # 本轮请求及宿主设置的收集上限。
            "question": question.strip(),
            "provided_urls_only": bool(supplied),
            "defer_user_question": defer_user_question,
            "target_count": target_count,
            "max_attempts": max_attempts,
            "max_pages": max_pages,
            # 搜索候选、检查结果及读取进度。
            "attempt": 0,
            "query": "",
            "feedback": "",
            "candidates": [],
            "review_batches": [],
            "unreviewed": [],
            "review_timeout_candidates": [],
            "accepted": supplied,
            "failed_attempts": 0,
            "read_index": 0,
            "pages": [],
            "page_extractions": [],
            "read_failures": [],
            # 汇总、失败及最终用户交互状态。
            "needs_summary": False,
            "summary_deferred": False,
            "summary_length_exceeded": False,
            "summary": None,
            "effective_count": 0,
            "workflow_error_stage": None,
            "workflow_error_kind": None,
            "status": "running",
            "message": "",
            "user_options": [],
            "stop_reason": "",
            "report": None,
            "waiting_question": None,
        }
        # 每轮包含query和review两个节点；recursion_limit限制图的步数，
        # 不是模型输出token或单次HTTP超时。
        # LangGraph的通用接口返回类型较宽；该图以ResearchState构建，
        # cast只向类型检查器说明约定，不会在运行时执行字段校验。
        try:
            result = cast(ResearchState, await self._graph.ainvoke(cast(Any, state), config=config))
        except Exception as error:
            # 捕获图运行故障，不捕获取消；保留最近成功检查点供调用方恢复。
            result = await self._execution_error(config=config, fallback=state, error=error)
        # LangGraph的Interrupt对象不是JSON；公开问题字段已保存在waiting_question中。
        result.pop("__interrupt__", None)  # type: ignore[typeddict-item]
        return result

    @log_operation("workflow.WebResearchWorkflow.resume")
    async def resume(self, *, thread_id: str) -> ResearchState:
        """恢复同一实例中未完成的任务；失败的节点会从头执行。

        thread_id必须与run一致。状态仅存在本实例内存中，进程退出无法恢复；
        没有检查点或任务已完成时抛ValueError，不自动重试或恢复用户交互。
        """
        if not thread_id or not thread_id.strip():
            raise ValueError("任务编号不能为空。")
        config: RunnableConfig = {"configurable": {"thread_id": thread_id}}
        snapshot = await self._graph.aget_state(config)
        if not snapshot.values or not snapshot.next:
            raise ValueError("任务不存在或没有待恢复的节点。")
        if "ask" in snapshot.next:
            raise ValueError("任务正在等待用户回答，请使用回答恢复方法。")
        # 输入None表示继续检查点中的待执行节点，不重新提交初始状态。
        config["recursion_limit"] = max(25, snapshot.values["max_attempts"] * 12 + snapshot.values["max_pages"] * 2 + 4)
        try:
            result = cast(ResearchState, await self._graph.ainvoke(None, config=config))
        except Exception as error:
            result = await self._execution_error(config=config, fallback=cast(ResearchState, snapshot.values), error=error)
        result.pop("__interrupt__", None)  # type: ignore[typeddict-item]
        return result

    async def _execution_error(self, *, config: RunnableConfig, fallback: ResearchState, error: Exception) -> ResearchState:
        """读取最后成功的检查点并生成安全报告；不覆盖图状态或吞掉取消。

        参数：config：本次 LangGraph 运行配置，包含检查点编号和回调；fallback：图异常时可用于构造失败结果的状态；error：待分类的异常，不作为原文写入公开结果。
        """
        logger.error("event=research_execution_failed error_location=%s", safe_error_location(error))
        snapshot = await self._graph.aget_state(config)
        result = cast(ResearchState, dict(snapshot.values or fallback))
        result["workflow_error_stage"] = snapshot.next[0] if snapshot.next else None
        result["workflow_error_kind"] = self._execution_failure_kind(error, result["workflow_error_stage"])
        return finalize_research(result, question_id=uuid4().hex)

    @staticmethod
    def _execution_failure_kind(error: Exception, stage: str | None) -> str:
        """图执行失败与分段失败有不同分类，查询格式错误仅适用于查询阶段。

        参数：error：待分类的异常，不作为原文写入公开结果；stage：发生错误的工作流节点名称。
        """
        if isinstance(error, (OpenAITimeoutError, TimeoutError)):
            return "model_timeout"
        if stage == "query" and isinstance(error, OutputParserException):
            return "query_format"
        if isinstance(error, OpenAIConnectionError):
            return "model_connection"
        return "execution_failed"


    def _ask(self, state: ResearchState) -> ResearchState:
        """调用通用询问；恢复时节点重跑，问题编号来自此前保存的状态。

        参数：state：当前工作流状态，包含前面节点写入的资料和路由结果。
        """
        data = state["waiting_question"]
        if data is None:
            raise ValueError("任务没有待回答的问题。")
        question = UserQuestion(**{**data, "options": tuple(data["options"])})
        answer = ask_user(question)
        result = self.apply_user_decision(state, answer)
        result["waiting_question"] = None
        return result

    @log_operation("workflow.WebResearchWorkflow.answer")
    async def answer(self, *, thread_id: str, question_id: str, answer: str) -> ResearchState:
        """在同一实例中恢复待回答任务；此方法不接收文件，也不是HTTP接口。

        参数：thread_id：本次任务的检查点编号，用于定位同一工作流实例中的状态；question_id：等待回答的问题编号，用于匹配检查点中的问题；answer：用户对等待问题的回答。
        """
        if not thread_id.strip() or not question_id.strip():
            raise ValueError("任务编号和问题编号不能为空。")
        config: RunnableConfig = {"configurable": {"thread_id": thread_id}}
        snapshot = await self._graph.aget_state(config)
        if not snapshot.values or "ask" not in snapshot.next:
            raise ValueError("任务不存在或当前没有等待回答的问题。")
        # 先核对编号，错误请求不能触发图执行或覆盖已保存的暂停状态。
        question = snapshot.values.get("waiting_question")
        if not question or question["question_id"] != question_id:
            raise ValueError("问题编号与当前等待的问题不一致。")
        config["recursion_limit"] = max(25, snapshot.values["max_attempts"] * 12 + snapshot.values["max_pages"] * 2 + 4)
        return cast(ResearchState, await self._graph.ainvoke(
            Command(resume={"question_id": question_id, "answer": answer}), config=config))

    async def get_pending_question(self, *, thread_id: str) -> dict | None:
        """查询本实例中真正处于暂停状态的问题；不存在或未暂停时返回None。

        参数：thread_id：本次任务的检查点编号，用于定位同一工作流实例中的状态。
        """
        if not thread_id.strip():
            raise ValueError("任务编号不能为空。")
        snapshot = await self._graph.aget_state({"configurable": {"thread_id": thread_id}})
        if "ask" not in snapshot.next:
            return None
        return snapshot.values.get("waiting_question")

    @staticmethod
    def _finalize(state: ResearchState) -> ResearchState:
        """图节点分配问题编号，结束规则和报告由领域模块负责。

        参数：state：当前工作流状态，包含前面节点写入的资料和路由结果。
        """
        if (state["defer_user_question"] and not state["workflow_error_kind"]
                and not state["review_timeout_candidates"] and not state["summary_length_exceeded"]):
            # 只在确实收集到要点时标记上层汇总，保留无结果或搜索失败时的停止原因。
            extracted = [WebSummaryPoint.model_validate(point)
                         for page in state["page_extractions"] for point in page["points"]]
            if extracted:
                summary = WebResearchSummary(points=extracted, gaps=[], issues=[], follow_links=[])
                source_ids = {source for point in extracted for source in point.candidate_ids}
                state = state.copy()
                state["summary"] = summary.model_dump()
                state["effective_count"] = len(source_ids)
                state["needs_summary"] = False
                state["summary_deferred"] = True
                # 到达此分支时网页提炼已结束，读取下标含失败和重复页，有要点的来源按编号去重。
                logger.info("event=research_summary_deferred attempted=%d usable=%d failed=%d points=%d",
                            state["read_index"], len(source_ids), len(state["read_failures"]), len(extracted))
        return finalize_research(state, question_id=uuid4().hex)

    # 保持已有Python调用入口；实现与工作流编排分离。
    apply_user_decision = staticmethod(apply_research_decision)
