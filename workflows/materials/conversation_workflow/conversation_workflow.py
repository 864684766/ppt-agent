"""按意图编排网页、文件、汇总及人工决定；不负责HTTP或资源创建。"""

from workflows.materials.conversation_workflow.conversation_routes import _route_network, _route_analysis, _route_after_file, _route_finalized, _route_answer

from collections import OrderedDict
from dataclasses import replace
from uuid import uuid4
import asyncio
import logging
import re
from typing import cast

from langchain_core.runnables import RunnableConfig
from langchain_core.callbacks import BaseCallbackHandler
from langgraph.checkpoint.memory import InMemorySaver
from workflows.materials.conversation_workflow.access_permissions import WEB_SCOPE, check_web_access, permission_answer
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from workflows.materials.conversation_workflow.conversation_report import (
    _source_target, _finalize,
)
from workflows.materials.material_collection_workflow import MaterialCollectionWorkflow
from agents.materials.material_summary_agent import MaterialSummaryAgent, MaterialSummaryOutputError
from agents.materials.request_analysis_agent import RequestAnalysisAgent
from agents.materials.skill_agent import SkillAgent, SkillCallLimitReached
from models.interaction.ask_user_contract import AskUserInput
from models.skills.skill_decision import SkillActivation, SkillNextAction, SkillToolCall
from workflows.materials.conversation_workflow.skill_review import AccessResolver, SkillReview, resolve_access
from langchain_openai.chat_models.base import OpenAIConnectionError, OpenAITimeoutError
from openai import LengthFinishReasonError
from diagnostics.operation_logging import log_operation, safe_error_location
from domain.skills.skill_command import SkillCommandError
from domain.materials.outline_revision import apply_page_scope, outline_snapshot, outline_instruction
from domain.materials.material_outline_draft import draft_from_material_points
from domain.materials.material_summary_inputs import outline_input_points, file_summary_points, web_summary_points
from domain.web.provided_web_addresses import provided_web_candidates
from models.materials.request_analysis import RequestAnalysis, RequestAnalysisResult
from models.interaction.user_question import UserQuestion
from models.materials.file_extraction import FileExtraction
from models.materials.material_collection_state import MaterialCollectionState, TopicMaterials
from models.materials.material_summary import MaterialInputPoint
from workflows.materials.outline_preview import publish_outline_preview
from workflows.interaction.ask_user import ask_user
from workflows.web.web_research_workflow.web_research_workflow import WebResearchWorkflow
from workflows.web.research_progress import notify_progress

logger = logging.getLogger(__name__)



class PreviousMaterialTaskNotFound(ValueError):
    """上一轮任务不存在，或尚未形成可供续接的结果。"""


class ConversationWorkflow:
    """按本轮意图调度资料能力；内存检查点与本实例同生命周期。"""

    def __init__(self, *, request_agent: RequestAnalysisAgent, web_workflow: WebResearchWorkflow, file_workflow: MaterialCollectionWorkflow,
                 summary_agent: MaterialSummaryAgent, target_count: int = 5, skill_agent: SkillAgent | None = None,
                 resolve_skill_access: AccessResolver = resolve_access) -> None:
        """借用需求分析、网页、附件与汇总组件。未注入技能组件时拒绝技能分支。宿主可注入访问解析函数，解析失败时停止，目标来源数须在 1 到 20 之间。"""
        if not 1 <= target_count <= 20:
            raise ValueError("目标来源数须为1至20。")
        # 同一个事件循环中先登记再 await，防止同一任务被双击并发恢复。
        self._answering: set[str] = set()
        self._web = web_workflow
        self._request = request_agent
        self._skill_agent = skill_agent
        # 按问题隔离待补参的技能，避免把正文写进每一步的图检查点。
        self._pending_skills: OrderedDict[str, SkillActivation] = OrderedDict()
        # 模型和审核使用同一份清单，未启用技能时没有可放行的操作。
        self._skill_review = SkillReview(resolve_skill_access, skill_agent.operations if skill_agent else {})
        self._file = file_workflow
        self._summary = summary_agent
        self._target_count = target_count
        graph = StateGraph(MaterialCollectionState)
        graph.add_node("analyze", self._analyze)
        # 所有联网路径共用同一个检查点，未批准前不会启动网页或并行任务。
        graph.add_node("network", check_web_access)
        graph.add_conditional_edges("network", _route_network)
        graph.add_node("parallel", self._collect_parallel)
        graph.add_node("web", self._collect_web)
        graph.add_node("file", self._file.collect)
        graph.add_node("summarize", self._summarize)
        graph.add_node("finalize", _finalize)
        graph.add_node("ask", self._ask)
        graph.add_edge(START, "analyze")
        graph.add_conditional_edges("analyze", _route_analysis)
        graph.add_edge("web", "summarize")
        graph.add_edge("parallel", "summarize")
        graph.add_conditional_edges("file", _route_after_file)
        graph.add_edge("summarize", "finalize")
        graph.add_conditional_edges("finalize", _route_finalized)
        graph.add_conditional_edges("ask", _route_answer)
        self._graph = graph.compile(checkpointer=InMemorySaver())

    @log_operation("workflow.ConversationWorkflow.run")
    async def run(self, *, thread_id: str, question: str, file_name: str | None = None,
                  file_content: bytes | None = None, allow_web: bool | None = None,
                  callbacks: list[BaseCallbackHandler] | None = None,
                  previous_task_id: str | None = None,
                  access_permissions: dict | None = None) -> MaterialCollectionState:
        """收集一轮资料。指定上一轮时，沿用提炼要点和来源并创建新检查点。

        参数：thread_id：本次任务的检查点编号；question：本轮需求；file_name 和 file_content：可选附件名称与字节；allow_web：False 禁止网页检索及技能联网，True 仅允许普通网页检索，None 按本轮权限决定；callbacks：本次模型回调；previous_task_id：要续接的上一轮编号；access_permissions：调用方本次提交的访问权限快照，None 表示逐项询问。
        """
        if not thread_id.strip() or not question.strip():
            raise ValueError("任务编号和用户问题不能为空。")
        if (file_name is None) != (file_content is None) or (file_name is not None and not file_name.strip()):
            raise ValueError("附件文件名和字节必须同时提供。")
        config: RunnableConfig = {"configurable": {"thread_id": thread_id}}
        if callbacks:
            config["callbacks"] = callbacks
        if (await self._graph.aget_state(config)).values:
            raise ValueError("任务编号已存在。")
        previous = await self._previous_materials(previous_task_id) if previous_task_id else {}
        # 原始输入单独保存，避免把拼接后的追问和选项误当作用户提供的正文。
        selected_answer = question
        user_message = "" if question in previous.get("pending_options", []) else question
        if previous.get("clarification_question"):
            # 聊天框只传来本轮短答。先从上一轮检查点补齐问答，再初始化新状态，
            # 后面的意图分析才能知道“字面意义上的”回答的是哪一个问题。
            question = self._clarified_question(previous["pending_request"], previous["clarification_question"], question)
        state = self._initialize_state(
            thread_id=thread_id, question=question, user_message=user_message, file_name=file_name, file_content=file_content,
            allow_web=allow_web, previous_materials=previous,
        )
        # 选项文字是用户确认的技能答案，但不能作为用户新提交的大纲正文。
        if previous.get("skill_question_id") and not user_message:
            state["user_inputs"][-1] = selected_answer
        # 授权取自当前请求，不沿用上一轮检查点，避免用户清除设置后继续生效。
        state["access_permissions"] = access_permissions or {"full_access": False, "scopes": []}
        try:
            # 复制图的返回状态，避免清理内部字段时修改图返回的原对象。
            # LangGraph 的泛型存根未保留此图的 TypedDict 输入类型。
            result = dict(await self._graph.ainvoke(state, config=config))  # type: ignore[arg-type]
        except Exception as error:
            # 图故障返回安全报告；保留检查点，取消不在Exception内，不转成成功。
            logger.error("event=material_collection_failed error_location=%s", safe_error_location(error))
            snapshot = await self._graph.aget_state(config)
            result = dict(snapshot.values or state)
            result.update(status="interrupted", message="资料整理发生错误，请检查服务日志。",
                          waiting_question=None, file_content=None)
            web = result.get("web")
            file = result.get("file")
            result["report"] = {"web": web.get("report") if web else None,
                                "file": file.get("report") if file else None,
                                "source_count": None, "target_source_count": self._target_count, "issues": []}
        result.pop("__interrupt__", None)
        # 不向调用方暴露附件字节；暂停后的检查点仍保留原始文件供恢复使用。
        result["file_content"] = None
        return cast(MaterialCollectionState, result)

    def _initialize_state(self, *, thread_id: str, question: str, user_message: str, file_name: str | None,
                          file_content: bytes | None, allow_web: bool | None,
                          previous_materials: dict) -> MaterialCollectionState:
        """构造本轮初始状态；复制来源映射，避免修改上一轮检查点。

        参数：thread_id：本次任务的检查点编号，用于定位同一工作流实例中的状态；question：用户本轮的需求文字；user_message：本轮用户实际输入，用于核对可引用原文；file_name：本轮上传的文件名，无附件时为 None；file_content：本轮上传的文件字节，无附件时为 None；allow_web：是否允许联网，False 表示明确禁止；previous_materials：上一轮恢复出的主题、要点和来源快照。
        """
        file_sources = dict(previous_materials.get("file_sources", {}))
        source_id = None
        if file_name is not None:
            # 同一会话每轮上传的文件独立编号，切换主题后也能追加到同一份大纲。
            source_id = f"uploaded_file_{thread_id}"
            file_sources[source_id] = file_name
        return {
            # 当前需求和意图分析结果。
            "question": question,
            "user_message": user_message,
            "user_inputs": [*previous_materials.get("user_inputs", []), user_message],
            "skill_question_id": previous_materials.get("skill_question_id"),
            # 澄清续答仅继承明确禁止，模型和审核统一读取本轮状态。
            "allow_web": False if previous_materials.get("allow_web") is False else allow_web,
            "analysis": None,
            "question_kind": None,
            "use_current": False,
            # 续轮继承的资料与本轮文件标识。
            "prior_topic": previous_materials.get("prior_topic", ""),
            "last_chat_exchange": previous_materials.get("last_chat_exchange", ""),
            "topic_materials": previous_materials.get("topic_materials", {}),
            "prior_inputs": previous_materials.get("prior_inputs", []),
            "prior_outline": previous_materials.get("prior_outline"),
            "prior_pages": previous_materials.get("prior_pages", []),
            "file_sources": file_sources,
            "file_source_id": source_id,
            "file_name": file_name,
            "file_content": file_content,
            # 本轮收集、汇总和最终交互状态。
            "target_count": self._target_count,
            "web": None,
            "file": None,
            "permission_scope": None,
            "access_permissions": {"full_access": False, "scopes": []},
            "summary_inputs": [],
            "summary": None,
            "outline": None,
            "outline_error": None,
            "status": "running",
            "message": "",
            "report": None,
            "waiting_question": None,
        }
    async def _previous_materials(self, task_id: str) -> dict:
        """读取上一轮检查点，选出新一轮可沿用的主题、要点、大纲和来源。

        task_id是上一轮的工作流编号，检查点只存在于当前工作流实例的内存中。
        上一轮不存在或状态不能续接时抛出PreviousMaterialTaskNotFound。
        """
        # aget_state按thread_id读取该任务最近保存的检查点；它不会重新执行上一轮。
        snapshot = await self._graph.aget_state({"configurable": {"thread_id": task_id}})
        # values是检查点中的状态字典；不存在的任务通常得到空字典。
        previous = snapshot.values
        # 已完成、中断或等待用户的轮次可以作为新一轮的资料起点；运行中等状态不能续接。
        if previous.get("status") not in {"completed", "interrupted", "awaiting_user"}:
            raise PreviousMaterialTaskNotFound
        active_topic = previous.get("prior_topic") or (previous.get("outline") or {}).get("title", "")
        active_materials = self._snapshot_materials(previous)
        # 每轮只保存当前主题的最新一份资料，其余主题沿用原快照。
        topic_materials = dict(previous.get("topic_materials", {}))
        if active_topic and (active_materials["prior_inputs"] or active_materials["prior_outline"]):
            topic_materials[active_topic] = active_materials
        # 聊天框按上一轮编号提交。仅在该检查点正等待需求澄清时绑定这次回答。
        clarification_context = {}
        if previous["status"] == "awaiting_user" and previous.get("question_kind") == "clarification":
            # 用户也可输入“第二个”，将卡片上的候选按显示顺序交给模型。
            waiting = previous["waiting_question"]
            prompt = waiting["question"]
            if waiting["options"]:
                prompt += "\n可选回答：" + "、".join(waiting["options"])
            clarification_context = {"pending_request": previous["question"],
                                     "allow_web": previous["allow_web"],
                                     "skill_question_id": previous.get("skill_question_id"),
                                     "user_inputs": previous["user_inputs"],
                                     "pending_options": waiting["options"], "clarification_question": prompt}
        # 最近一次普通对话可能包含助手刚提出的操作建议，供下一轮短答确认。
        previous_plan = (previous.get("analysis") or {}).get("plan") or {}
        exchange = ""
        if previous_plan.get("source_mode") == "chat":
            exchange = f"用户：{previous['question'][-600:]}\n助手：{previous['message'][-1200:]}"
        elif clarification_context:
            exchange = previous.get("last_chat_exchange", "")
        return {**clarification_context, **active_materials, "last_chat_exchange": exchange,
                "prior_topic": active_topic, "topic_materials": topic_materials}

    @staticmethod
    def _snapshot_materials(previous: dict) -> TopicMaterials:
        """从上一轮状态提取主题资料与来源定位，供续轮复用。

        参数：previous：上一轮已保存的工作流状态。
        """
        pages = {page["candidate_id"]: page for page in previous.get("prior_pages", [])}
        # 重新读取同一页时保留最新来源信息。
        pages.update({page["candidate_id"]: page for page in (previous.get("web") or {}).get("pages", [])})
        return {"prior_inputs": previous.get("summary_inputs") or previous.get("prior_inputs", []),
                "prior_outline": outline_snapshot(previous),
                "prior_pages": list(pages.values()), "file_sources": previous.get("file_sources", {})}

    @staticmethod
    def _clarified_question(request: str, clarification: str, answer: str) -> str:
        """返回供意图分析阅读的完整问答文本。

        request 是引发追问的用户请求，可能已包含更早的澄清记录。
        clarification 是助手实际展示的追问，answer 是用户刚提交的回答。
        保留三者的顺序，使“第一个”等短答能指向追问里的选项。
        """
        return f"{request}\n助手追问：{clarification}\n用户回答：{answer}"

    @staticmethod
    def _turn_question(state: MaterialCollectionState, *, for_analysis: bool = False) -> str:
        """根据 state 组装意图分析输入。首轮直接返回用户请求，续轮将旧主题标为参考背景。

        参数：state：当前工作流状态，包含前面节点写入的资料和路由结果；for_analysis：是否在需求分析输入中附加历史主题列表。
        """
        previous = state["prior_topic"]
        parts = []
        if previous:
            parts.append(f"当前主题：{previous}")
        if for_analysis and state["topic_materials"]:
            parts.append("历史主题列表：" + "、".join(state["topic_materials"]))
        if state.get("last_chat_exchange"):
            parts.append(f"最近对话：\n{state['last_chat_exchange']}")
        # 保留旧页顺序，使“缩短第二页标题”等编辑要求能定位到页面。
        # 手工页没有独立来源标题，汇总模型也需要页名才能理解用户要修改的对象。
        manual = any(ref["kind"] == "outline" for item in state["prior_inputs"] for ref in item["references"])
        if (for_analysis or manual) and state["prior_outline"]:
            outline = state["prior_outline"]
            titles = "、".join(slide["title"] for slide in outline["slides"])
            parts.append(f"已有大纲：{outline['title']}，依次为：{titles}")
        parts.append(f"本轮用户要求：{state['question']}")
        return "\n".join(parts)

    async def _analyze(self, state: MaterialCollectionState) -> dict:
        """先判断需求；分析失败直接中断，不进入资料收集。

        参数：state：当前工作流状态，包含前面节点写入的资料和路由结果。
        """
        notify_progress("analyze")
        outcome = await self._analyze_request(state)
        if isinstance(outcome, SkillActivation):
            activation = replace(outcome, user_inputs=tuple(state["user_inputs"]))
            return await self._run_skill(state, activation)
        return self._analysis_result(state, outcome)

    async def _run_skill(self, state: MaterialCollectionState, activation: SkillActivation,
                         approved: SkillToolCall | None = None) -> dict:
        """从入口或已获准的原请求继续，直到交付、暂停或失败。每次新调用都重新审核。"""
        try:
            if self._skill_agent is None:
                raise RuntimeError("未配置技能决策组件。")
            while True:
                if approved is None:
                    notify_progress("skill")
                    paths, action = await self._skill_agent.decide(activation)
                else:
                    # 只消费已获准的原调用。执行结果回到模型，安装验证通过则直接审核原命令。
                    kind = self._skill_agent.operations[approved.operation].kind
                    notify_progress("search" if kind == "search" else "skill")
                    completed = await self._skill_agent.execute_approved(approved)
                    if isinstance(completed, SkillActivation):
                        activation, approved = completed, None
                        continue
                    action = completed
                    paths = [activation.entry["resource_path"], *activation.references]
                outcome = self._skill_outcome(activation, paths, action)
                if isinstance(action, (str, AskUserInput)):
                    break
                review = self._skill_review.start(state, action)
                if not isinstance(review, SkillToolCall):
                    # 未批准、审核失败或仅支持提议的操作立即结束本轮。
                    return {"analysis": outcome.model_dump(), **review}
                approved = review
        except SkillCommandError as error:
            # 只转发执行器专门构造的公开错误，原始进程输出及密钥不进入图状态。
            logger.warning("event=skill_command_failed location=%s", safe_error_location(error))
            outcome = RequestAnalysisResult(status="failed", plan=None, error_code="skill_command_failed",
                                            message=str(error))
        except SkillCallLimitReached as error:
            # 预算由部署方设置，单独报告以便定位。
            logger.warning("event=skill_call_limit location=%s", safe_error_location(error))
            outcome = RequestAnalysisResult(status="failed", plan=None, error_code="skill_call_limit",
                message="已达到技能模型调用上限，尚未完成决策。请检查 SKILL_MAX_MODEL_CALLS 配置。")
        except Exception as error:
            logger.error("event=skill_decision_failed location=%s", safe_error_location(error))
            outcome = RequestAnalysisResult(status="failed", plan=None, error_code="skill_decision_failed",
                                         message="技能决策未完成，请检查模型回复、工具请求和技能资源。")
        # 普通追问和最终答复不能携带上一张授权卡片的范围。
        question_id = None
        if outcome.plan and outcome.plan.clarification:
            question_id = uuid4().hex
            self._pending_skills[question_id] = activation
            if len(self._pending_skills) > 32:
                self._pending_skills.popitem(last=False)
        return {"permission_scope": None, "question_kind": None, "skill_question_id": None,
                **self._analysis_result(state, outcome, question_id)}

    def _analysis_result(self, state: MaterialCollectionState, outcome: RequestAnalysisResult,
                         skill_question_id: str | None = None) -> dict:
        """将普通计划或技能答复转换为图更新，追问时沿用技能快照编号。"""
        data = outcome.model_dump()
        # 决策失败或仍需外部操作时，不进入资料流程。
        if outcome.status != "completed" or outcome.plan is None:
            return {"analysis": data, "status": "interrupted", "message": outcome.message,
                    "waiting_question": None, "skill_question_id": None}
        plan = outcome.plan
        if plan.clarification:
            # 追问期间保留主题与资料。用户确认后再选择本轮资料。
            reason = outcome.message if skill_question_id else "需要补充信息后才能继续。"
            question = {"question_id": skill_question_id or uuid4().hex, "question": plan.clarification, "reason": reason,
                        "options": plan.options, "allow_free_text": True}
            return {"analysis": data, "status": "awaiting_user", "message": plan.reply or (reason if skill_question_id else "需要补充需求。"),
                    "skill_question_id": skill_question_id, "question_kind": "clarification", "waiting_question": question}
        if plan.source_mode == "chat":
            # 只有交互问答留在聊天区。正文由后续大纲节点产出。
            return {"analysis": data, "status": "completed", "message": plan.reply, "waiting_question": None}
        selected_materials = self._select_topic_materials(state, plan)
        # 只有唯一匹配的内容页可以修改。找不到目标时先询问，不按相似标题猜测。
        if plan.target_title:
            pages = (selected_materials["prior_outline"] or {}).get("slides", [])
            targets = [page for page in pages if page["title"] == plan.target_title]
            if len(targets) != 1 or targets[0]["role"] != "content":
                question = {"question_id": uuid4().hex, "question": "请指定要修改的内容页标题。",
                            "reason": "未找到唯一对应的内容页。", "options": [], "allow_free_text": True}
                return {"analysis": data, "status": "awaiting_user", "question_kind": "clarification",
                        "waiting_question": question, "message": "需要确认修改位置。"}
        inputs = outline_input_points(previous=selected_materials["prior_inputs"],
                                      outline=selected_materials["prior_outline"], user_message=state["user_message"],
                                      user_quotes=plan.user_quotes)
        update = {**selected_materials, "analysis": data, "prior_inputs": inputs}
        if plan.source_mode == "existing" and not inputs:
            # 没有正文不能直接汇总。可联网时获取资料，禁止联网时请用户明确补充。
            if state["allow_web"] is False:
                question = {"question_id": uuid4().hex, "question": "请提供参考资料，或允许联网查找相关信息。",
                            "reason": "目前没有可用于整理的正文。", "options": [], "allow_free_text": True}
                return {**update, "status": "awaiting_user", "message": "需要补充资料。",
                        "question_kind": "clarification", "waiting_question": question}
            data["plan"]["source_mode"] = "web"
        return {**update, "status": "running", "waiting_question": None, "question_kind": None}

    async def _analyze_request(self, state: MaterialCollectionState) -> RequestAnalysisResult | SkillActivation:
        """检查明确缺少对象的整理指令，其余语义判断交给意图分析 Agent。

        参数：state：当前工作流状态，包含前面节点写入的资料和路由结果。
        """
        # 续答复用入口与已读文件，重新取本轮限制。附带新文件时重新判断任务。
        pending = self._pending_skills.pop(state["skill_question_id"], None) if state["skill_question_id"] else None
        if pending and not state["file_name"]:
            task = {**pending.task, "message": self._turn_question(state, for_analysis=True),
                    "allow_web": state["allow_web"]}
            # 用户主动补充条件开始新的决策轮次，保留已完成的工具结果。
            return replace(pending, task=task, model_calls=0)
        # 只匹配本轮用户原话。提供了明确对象、点选选项或上传资料时照常分析。
        if not state["file_name"] and re.fullmatch(
            r"(?:请)?(?:帮我|给我)?(?:整理|做|生成|列)(?:一下|成|出)?(?:一份|一个|个)?\s*(?:PPT\s*)?大纲(?:吧|一下)?[。？?！!]*",
            state["user_message"].strip(), re.IGNORECASE,
        ):
            return RequestAnalysisResult(status="completed", error_code=None, message="需要确认整理对象。",
                plan=RequestAnalysis(source_mode="undetermined", clarification="你希望把哪个话题或哪段内容整理成大纲？"))
        return await self._request.analyze(
            message=self._turn_question(state, for_analysis=True), has_file=state["file_name"] is not None,
            allow_web=state["allow_web"], previous_points=tuple(item["content"] for item in state["prior_inputs"]))

    def _skill_outcome(self, activation: SkillActivation, paths: list[str],
                       action: str | SkillNextAction | SkillToolCall | AskUserInput) -> RequestAnalysisResult:
        """将已读路径和模型决定转换为公开摘要，追问和直接回复复用已有计划。"""
        if isinstance(action, AskUserInput):
            plan = RequestAnalysis(source_mode="undetermined", clarification=action.question, options=action.options)
            return RequestAnalysisResult(status="completed", error_code=None, message=action.reason, plan=plan)
        if isinstance(action, str):
            # 模型已给出最终正文，直接交付技能回答，复用现有对话出口，不额外调用总结模型。
            return RequestAnalysisResult(status="completed", plan=RequestAnalysis(
                source_mode="chat", reply=action), error_code=None, message="技能已完成回答。")
        # 只公开操作名称，不将外部请求参数或凭据发送给客户端。
        rule = self._skill_agent.operations.get(action.operation)
        notice = f"下一步建议{rule.label}，尚未执行。" if rule else "操作未启用。"
        return RequestAnalysisResult(status="skill_decided", plan=None, error_code=None,
            message=f"已读取 {activation.entry['skill_id']} 的 {'、'.join(paths)}。{notice}")

    @staticmethod
    def _select_topic_materials(state: MaterialCollectionState, plan: RequestAnalysis) -> dict:
        """按计划选择本轮资料。点回历史主题时使用该主题的来源定位。

        参数：state：当前工作流状态，包含前面节点写入的资料和路由结果；plan：需求分析生成的来源与主题计划。
        """
        topic = plan.topic.strip()
        if plan.topic_relation == "new":
            # 新主题只接收本轮正文和附件，其他主题的快照留待明确点回。
            materials = TopicMaterials(prior_inputs=[], prior_outline=None, prior_pages=[], file_sources={})
        elif topic in state["topic_materials"] and topic != state["prior_topic"]:
            materials = state["topic_materials"][topic]
        else:
            materials = TopicMaterials(prior_inputs=state["prior_inputs"], prior_outline=state["prior_outline"],
                                       prior_pages=state["prior_pages"], file_sources=state["file_sources"])
        file_sources = dict(materials["file_sources"])
        if state["file_source_id"]:
            file_sources[state["file_source_id"]] = state["file_name"]
        # 后续搜索和汇总只读取当前主题，最近问答仅在意图分析时用于理解上下文。
        active_topic = topic or (state["prior_topic"] if plan.topic_relation == "continue" else "")
        return {**materials, "prior_topic": active_topic, "file_sources": file_sources, "last_chat_exchange": ""}




    async def _collect_parallel(self, state: MaterialCollectionState, config: RunnableConfig) -> dict:
        """并发收集两个独立来源，等待两者结束后汇总。

        参数：state：当前工作流状态，包含前面节点写入的资料和路由结果；config：本次 LangGraph 运行配置，包含检查点编号和回调。
        """
        web, file = await asyncio.gather(self._collect_web(state, config), self._file.collect(state))
        result = {**web, **file}
        if web.get("status") == "interrupted" or file.get("status") == "interrupted":
            result.update(status="interrupted", message="资料处理未完成，请检查日志。")
        return result

    async def _collect_web(self, state: MaterialCollectionState, config: RunnableConfig) -> dict:
        """先收集网页，不让网页子图提前询问；子图编号独立于上层编号。

        参数：state：当前工作流状态，包含前面节点写入的资料和路由结果；config：本次 LangGraph 运行配置，包含检查点编号和回调。
        """
        task_id = config["configurable"]["thread_id"]
        try:
            # 只有本轮提供的地址能触发直接读取，主题名称只用于帮助生成搜索词。
            question = state["question"]
            if state["prior_topic"]:
                topic = state["prior_topic"]
                for item in provided_web_candidates(topic):
                    topic = topic.replace(item["url"], "")
                question = f"本轮主题：{topic}\n用户要求：{question}"
            analysis = state["analysis"]
            plan = (analysis or {}).get("plan") or {}
            if plan.get("target_title"):
                # “第三页”本身不包含搜索对象。分析阶段已核对该标题唯一，
                # 把它交给搜索规划模型，帮助区分目标页与整份大纲中的其他主题。
                question += f"\n本轮指定的大纲页面：{plan['target_title']}"
            file = state["file"]
            if file and analysis and analysis.get("plan") and analysis["plan"]["execution_order"] == "file_then_web":
                points = file.get("points", [])
                if not points:
                    return {"status": "interrupted", "message": "文件未提炼出可用于搜索的内容。"}
                file_context = "\n".join(item["content"] for item in points)[:4000]
                question += "\n请根据以下文件要点确定搜索主题：\n" + file_context
            web = await self._web.run(thread_id=f"material-web-{task_id}", question=question,
                                      target_count=state["target_count"], defer_user_question=True)
            return {"web": web}
        except Exception as error:
            logger.error("event=material_web_failed error_location=%s", safe_error_location(error))
            return {"status": "interrupted", "message": "网页资料处理失败，请检查日志。"}

    async def _summarize(self, state: MaterialCollectionState) -> dict:
        """合并跨轮要点并生成当轮大纲，来源目标与获取故障记入报告。

        参数：state：当前工作流状态，包含前面节点写入的资料和路由结果。
        """
        file = FileExtraction.model_validate(state["file"]) if state["file"] else None
        points = self._collected_points(state, file)
        partial_inputs = [item.model_dump() for item in points]
        if not points:
            return self._empty_points_result(state, file)
        notify_progress("summarize")
        publish_outline_preview(points)
        try:
            # 资料来源与页面操作分别决定。只交付本轮页面，旧页留给快照和前端合并。
            request = self._turn_question(state) + "\n编排任务：" + outline_instruction(state)
            summary = await self._summary.summarize(question=request, points=points,
                final=True, target_count=_source_target(state), use_current=state["use_current"])
            # 在保存、报告及交付前统一页数，避免模型自行扩写成多页。
            summary = apply_page_scope(summary, state)
        except Exception as error:
            logger.error("event=material_summary_failed error_location=%s", safe_error_location(error))
            return self._summary_failure_result(error, points, partial_inputs)
        if summary.outline is None and summary.points:
            # 模型确认了可用内容但没有分页时，从其选出的依据组织草稿，保留缺口。
            selected = {point_id for point in summary.points for point_id in point.point_ids}
            draft = draft_from_material_points([point for point in points if point.point_id in selected])
            return {"summary": summary.model_dump(exclude={"outline"}), "outline": draft.outline.model_dump() if draft.outline else None,
                    "outline_error": "generation_failed", "summary_inputs": partial_inputs}
        return {"summary": summary.model_dump(exclude={"outline"}), "outline": summary.outline.model_dump() if summary.outline else None,
                "outline_error": None, "summary_inputs": partial_inputs}

    @staticmethod
    def _empty_points_result(state: MaterialCollectionState, file: FileExtraction | None) -> dict:
        """没有可用要点时保留原中断原因，区分网页和文件失败。

        参数：state：当前工作流状态，包含前面节点写入的资料和路由结果；file：本轮文件提炼结果，未处理文件时为 None。
        """
        if state["status"] == "interrupted":
            return {"summary_inputs": []}
        web = state["web"]
        if web and (web["status"] == "interrupted" or web["stop_reason"] == "search_failed" or web["unreviewed"]):
            return {"status": "interrupted", "message": web["message"], "summary_inputs": []}
        if file and file.status != "completed":
            return {"status": "interrupted", "message": "文件提炼未完成，暂时没有可编排的要点。", "summary_inputs": []}
        return {"summary_inputs": []}

    @staticmethod
    def _summary_failure_result(error: Exception, points: list[MaterialInputPoint], inputs: list[dict]) -> dict:
        """已知模型失败可回退草稿；未知异常只保留原始要点。

        参数：error：待分类的异常，不作为原文写入公开结果；points：已提炼的资料要点列表；inputs：与本轮资料要点对应的引用输入。
        """
        if isinstance(error, (OpenAITimeoutError, TimeoutError)):
            code = "model_timeout"
        elif isinstance(error, OpenAIConnectionError):
            code = "model_connection"
        elif isinstance(error, LengthFinishReasonError):
            code = "output_too_long"
        else:
            code = "generation_failed"
        if code == "generation_failed" and not isinstance(error, MaterialSummaryOutputError):
            return {"status": "interrupted", "message": "资料汇总和大纲生成未完成，已保留原始提炼要点。",
                    "outline_error": code, "summary_inputs": inputs}
        draft = draft_from_material_points(points)
        if draft.outline is None:
            return {"status": "interrupted", "message": "资料汇总未完成，暂无可编排的要点。",
                    "outline_error": code, "summary_inputs": inputs}
        return {"summary": draft.model_dump(exclude={"outline"}), "outline": draft.outline.model_dump(),
                "outline_error": code, "summary_inputs": inputs}

    @staticmethod
    def _collected_points(state: MaterialCollectionState, file: FileExtraction | None) -> list[MaterialInputPoint]:
        """沿用旧编号。同一网页跨轮重新提炼时追加新要点，保留不同内容。

        参数：state：当前工作流状态，包含前面节点写入的资料和路由结果；file：本轮文件提炼结果，未处理文件时为 None。
        """
        points = [MaterialInputPoint.model_validate(item) for item in state["prior_inputs"]]
        web = state["web"]
        additions = web_summary_points(extractions=web["page_extractions"]) if web else []
        if file and state["file_source_id"]:
            additions.extend(file_summary_points(extraction=file, source_id=state["file_source_id"], allow_partial=True))
        if not points:
            return additions
        used_ids = {point.point_id for point in points}
        seen = {(ref.kind, ref.source_id, point.content) for point in points for ref in point.references}
        for point in additions:
            reference = point.references[0]
            key = (reference.kind, reference.source_id, point.content)
            if reference.kind == "web" and key in seen:
                continue
            if point.point_id in used_ids:
                point.point_id += f":{len(points) + 1}"
            points.append(point)
            used_ids.add(point.point_id)
            seen.add(key)
        return points









    async def _ask(self, state: MaterialCollectionState) -> dict:
        """参数：state：当前工作流状态，包含前面节点写入的资料和路由结果。"""
        data = state["waiting_question"]
        if not data:
            raise ValueError("没有等待回答的问题。")
        answer = ask_user(UserQuestion(**{**data, "options": tuple(data["options"])}))
        if state["permission_scope"]:
            # 普通网页恢复检索节点，技能恢复原审核或已批准的调用，不重跑意图分析。
            if state["permission_scope"] != WEB_SCOPE:
                review = self._skill_review.resume(state, answer)
                if isinstance(review, SkillToolCall):
                    # 中断已恢复并消费原卡片，不能把这次许可沿用到新调用。
                    return await self._run_skill({**state, "permission_scope": None}, review.activation, review)
                return review
            return permission_answer(state, answer)
        # 需求澄清的自由回答补入问题，再让路由回到分析节点。
        if state["question_kind"] == "clarification":
            # 点击选项只确定范围。原任务恢复和聊天框续轮遵守相同的正文规则。
            return {"user_message": "" if answer in data["options"] else answer,
                    "user_inputs": [*state["user_inputs"], answer],
                    "question": ConversationWorkflow._clarified_question(state["question"], data["question"], answer),
                    "status": "running",
                    "waiting_question": None, "question_kind": None}
        # 用户选择自行提供资料：先结束本轮，等待后续资料接入。
        if answer == "provide_materials":
            return {"status": "needs_materials", "message": "等待用户提供资料。", "waiting_question": None}
        # 用户接受现有资料：标记后让路由回到汇总节点。
        if answer == "use_current":
            return {"status": "running", "use_current": True, "message": "正在按现有资料整理大纲。", "waiting_question": None}
        # 其余有效选项表示结束本次任务。
        return {"status": "cancelled", "message": "资料不足，任务已结束。", "waiting_question": None}

    @log_operation("workflow.ConversationWorkflow.answer")
    async def answer(self, *, thread_id: str, question_id: str, answer: str, permission_only: bool = False,
                     access_permissions: dict | None = None) -> MaterialCollectionState:
        """恢复等待中的问题；补充资料后的实际处理尚未接入。

        参数：thread_id 是待恢复任务编号；question_id 是等待回答的问题编号；answer 是用户回答；permission_only 为真时只能恢复访问授权卡片；access_permissions 是恢复请求的当前权限快照，None 表示逐项询问。
        """
        if thread_id in self._answering:
            raise ValueError("该任务正在恢复。")
        self._answering.add(thread_id)
        try:
            return await self._resume_question(thread_id, question_id, answer, permission_only, access_permissions)
        finally:
            self._answering.discard(thread_id)

    async def _resume_question(self, thread_id: str, question_id: str, answer: str, permission_only: bool,
                               access_permissions: dict | None) -> MaterialCollectionState:
        """用原任务编号找到暂停位置，核对问题编号和答案，返回恢复后的状态。过期卡片直接拒绝。"""
        config: RunnableConfig = {"configurable": {"thread_id": thread_id}}
        snapshot = await self._graph.aget_state(config)
        question = snapshot.values.get("waiting_question")
        if "ask" not in snapshot.next or not question:
            raise ValueError("任务不存在或没有等待中的问题。")
        # permission_only 由 HTTP 层设置，不能借授权入口回答其他类型的问题。
        if permission_only and not snapshot.values.get("permission_scope"):
            raise ValueError("当前没有访问授权申请。")
        if not question["allow_free_text"] and answer not in question["options"]:
            raise ValueError("选项无效。")
        if question["question_id"] != question_id:
            raise ValueError("问题编号不匹配。")
        # 恢复时同时替换快照，后续步骤以用户当前设置为准，不保留暂停前的长期许可。
        permissions = access_permissions or {"full_access": False, "scopes": []}
        result = dict(await self._graph.ainvoke(Command(
            resume={"question_id": question_id, "answer": answer}, update={"access_permissions": permissions}
        ), config=config))
        result.pop("__interrupt__", None)
        result["file_content"] = None
        return cast(MaterialCollectionState, result)
