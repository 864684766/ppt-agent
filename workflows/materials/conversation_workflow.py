"""按意图编排网页、文件、汇总及人工决定；不负责HTTP或资源创建。"""

from uuid import uuid4
import asyncio
import logging
import re
from collections.abc import Set
from typing import cast

from langchain_core.tools import BaseTool
from langchain_core.runnables import RunnableConfig
from langchain_core.callbacks import BaseCallbackHandler
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from workflows.materials.material_collection_workflow import MaterialCollectionWorkflow
from agents.materials.material_summary_agent import MaterialSummaryAgent, MaterialSummaryOutputError
from agents.materials.request_analysis_agent import RequestAnalysisAgent
from langchain_openai.chat_models.base import OpenAIConnectionError, OpenAITimeoutError
from openai import LengthFinishReasonError
from diagnostics.operation_logging import log_operation, safe_error_location
from domain.materials.material_outline_draft import draft_from_material_points
from domain.presentations.visual_data import visual_kind
from models.outlines.presentation_outline import OutlineBullet, OutlineSlide, PresentationOutline
from models.materials.material_summary import MaterialMergedPoint, MaterialReference, MaterialSummary
from domain.materials.material_summary_inputs import outline_input_points, file_summary_points, web_summary_points
from domain.web.provided_web_addresses import provided_web_candidates
from models.materials.request_analysis import RequestAnalysis, RequestAnalysisResult
from models.interaction.user_question import UserQuestion
from models.materials.file_extraction import FileExtraction
from models.materials.material_collection_state import MaterialCollectionState, TopicMaterials
from models.materials.material_summary import MaterialInputPoint
from workflows.materials.outline_preview import publish_outline_preview
from workflows.interaction.ask_user import ask_user
from workflows.web.web_research_workflow import WebResearchWorkflow
from workflows.web.research_progress import notify_progress

logger = logging.getLogger(__name__)



class PreviousMaterialTaskNotFound(ValueError):
    """上一轮任务不存在，或尚未形成可供续接的结果。"""


class ConversationWorkflow:
    """按本轮意图调度资料能力；内存检查点与本实例同生命周期。"""

    def __init__(self, *, request_agent: RequestAnalysisAgent, web_workflow: WebResearchWorkflow, file_workflow: MaterialCollectionWorkflow,
                 summary_agent: MaterialSummaryAgent, target_count: int = 5, read_skill: BaseTool | None = None) -> None:
        if not 1 <= target_count <= 20:
            raise ValueError("目标来源数须为1至20。")
        self._read_skill = read_skill
        self._web = web_workflow
        self._request = request_agent
        self._file = file_workflow
        self._summary = summary_agent
        self._target_count = target_count
        graph = StateGraph(MaterialCollectionState)
        graph.add_node("analyze", self._analyze)
        graph.add_node("skill", self._collect_skill)
        graph.add_conditional_edges("skill", self._route_after_skill)
        graph.add_node("parallel", self._collect_parallel)
        graph.add_node("web", self._collect_web)
        graph.add_node("file", self._file.collect)
        graph.add_node("summarize", self._summarize)
        graph.add_node("finalize", self._finalize)
        graph.add_node("ask", self._ask)
        graph.add_edge(START, "analyze")
        graph.add_conditional_edges("analyze", self._route_analysis)
        graph.add_edge("web", "summarize")
        graph.add_edge("parallel", "summarize")
        graph.add_conditional_edges("file", self._route_after_file)
        graph.add_edge("summarize", "finalize")
        graph.add_conditional_edges("finalize", self._route_finalized)
        graph.add_conditional_edges("ask", self._route_answer)
        self._graph = graph.compile(checkpointer=InMemorySaver())

    @log_operation("workflow.material_collection")
    async def run(self, *, thread_id: str, question: str, file_name: str | None = None,
                  file_content: bytes | None = None, allow_web: bool | None = None,
                  callbacks: list[BaseCallbackHandler] | None = None,
                  previous_task_id: str | None = None) -> MaterialCollectionState:
        """收集一轮资料。指定上一轮时，沿用提炼要点和来源并创建新检查点。"""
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
        user_message = "" if question in previous.get("pending_options", []) else question
        if previous.get("clarification_question"):
            # 聊天框只传来本轮短答。先从上一轮检查点补齐问答，再初始化新状态，
            # 后面的意图分析才能知道“字面意义上的”回答的是哪一个问题。
            question = self._clarified_question(previous["pending_request"], previous["clarification_question"], question)
        state = self._initialize_state(
            thread_id=thread_id, question=question, user_message=user_message, file_name=file_name, file_content=file_content,
            allow_web=allow_web, previous_materials=previous,
        )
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
        """构造本轮初始状态；复制来源映射，避免修改上一轮检查点。"""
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
            "allow_web": allow_web,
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
            "skill_inputs": [],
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
        """从上一轮状态提取主题资料与来源定位，供续轮复用。"""
        pages = {page["candidate_id"]: page for page in previous.get("prior_pages", [])}
        # 重新读取同一页时保留最新来源信息。
        pages.update({page["candidate_id"]: page for page in (previous.get("web") or {}).get("pages", [])})
        return {"prior_inputs": previous.get("summary_inputs") or previous.get("prior_inputs", []),
                "prior_outline": previous.get("outline") or previous.get("prior_outline"),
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
        """根据 state 组装意图分析输入。首轮直接返回用户请求，续轮将旧主题标为参考背景。"""
        previous = state["prior_topic"]
        parts = []
        if previous:
            parts.append(f"当前主题：{previous}")
        if for_analysis and state["topic_materials"]:
            parts.append("历史主题列表：" + "、".join(state["topic_materials"]))
        if state.get("last_chat_exchange"):
            parts.append(f"最近对话：\n{state['last_chat_exchange']}")
        # 保留旧页顺序，使“缩短第二页标题”等编辑要求能定位到页面。
        if state["prior_outline"]:
            outline = state["prior_outline"]
            titles = "、".join(slide["title"] for slide in outline["slides"])
            parts.append(f"已有大纲：{outline['title']}，依次为：{titles}")
        parts.append(f"本轮用户要求：{state['question']}")
        return "\n".join(parts)

    async def _analyze(self, state: MaterialCollectionState) -> dict:
        """先判断需求；分析失败直接中断，不进入资料收集。"""
        notify_progress("analyze")
        outcome = await self._analyze_request(state)
        data = outcome.model_dump()
        if outcome.status != "completed" or outcome.plan is None:
            return {"analysis": data, "status": "interrupted", "message": outcome.message, "waiting_question": None}
        plan = outcome.plan
        if plan.clarification:
            # 追问期间保留主题与资料。用户确认后再选择本轮资料。
            question = {"question_id": uuid4().hex, "question": plan.clarification, "reason": "需要补充信息后才能继续。",
                        "options": plan.options, "allow_free_text": True}
            return {"analysis": data, "status": "awaiting_user", "message": plan.reply or "需要补充需求。",
                    "question_kind": "clarification", "waiting_question": question}
        if plan.source_mode == "chat":
            # 只有交互问答留在聊天区。正文由后续大纲节点产出。
            return {"analysis": data, "status": "completed", "message": plan.reply, "waiting_question": None}
        selected_materials = self._select_topic_materials(state, plan)
        inputs = outline_input_points(previous=selected_materials["prior_inputs"],
                                      outline=selected_materials["prior_outline"], user_message=state["user_message"],
                                      user_quotes=plan.user_quotes)
        update = {**selected_materials, "analysis": data, "prior_inputs": inputs}
        if plan.source_mode == "existing" and not inputs and not plan.skill_id:
            # 没有正文不能直接汇总。可联网时获取资料，禁止联网时请用户明确补充。
            if state["allow_web"] is False:
                question = {"question_id": uuid4().hex, "question": "请提供参考资料，或允许联网查找相关信息。",
                            "reason": "目前没有可用于整理的正文。", "options": [], "allow_free_text": True}
                return {**update, "status": "awaiting_user", "message": "需要补充资料。",
                        "question_kind": "clarification", "waiting_question": question}
            data["plan"]["source_mode"] = "web"
        return {**update, "status": "running", "waiting_question": None, "question_kind": None}

    async def _analyze_request(self, state: MaterialCollectionState) -> RequestAnalysisResult:
        """检查明确缺少对象的整理指令，其余语义判断交给意图分析 Agent。"""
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

    @staticmethod
    def _select_topic_materials(state: MaterialCollectionState, plan: RequestAnalysis) -> dict:
        """按计划选择本轮资料。点回历史主题时使用该主题的来源定位。"""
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

    @staticmethod
    def _route_analysis(state: MaterialCollectionState) -> str:
        """先处理失败和澄清，再根据本轮资料计划选择下一节点。"""
        # 直接答复已经完成，分析失败也在此结束。
        if state["status"] in {"interrupted", "completed"}:
            return END
        # 缺少必需信息时先暂停询问，不能执行资料分支。
        if state["waiting_question"]:
            return "ask"
        analysis = state["analysis"]
        # 没有计划属于内部状态错误，不把它当作任何一种资料来源。
        if not analysis or not analysis.get("plan"):
            raise ValueError("需求分析未生成可执行计划。")
        plan = analysis["plan"]
        # 技能编号独立于资料来源：先读技能，再按来源计划读取网页、文件或汇总。
        if plan.get("skill_id"):
            return "skill"
        # 已有资料可满足要求时，跳过新的网页和文件读取，直接整理。
        if plan["source_mode"] == "existing":
            return "summarize"
        # 仅使用网页时进入网页子图，由它搜索和读取正文。
        if plan["source_mode"] == "web":
            return "web"
        # 仅文件和“先文件后网页”都先进入文件分支；文件完成后再判断下一步。
        if plan["source_mode"] == "file" or plan["execution_order"] == "file_then_web":
            return "file"
        # 其余有效计划为文件与网页相互独立，可并发处理后合并。
        return "parallel"

    @staticmethod
    def _route_after_file(state: MaterialCollectionState) -> str:
        """仅文件直接汇总；先文件后网页必须在文件成功后才搜索。"""
        file = state["file"]
        # 文件失败或中断时不以不完整内容驱动搜索；交给汇总节点保留结果及失败状态。
        if state["status"] == "interrupted" or not file or file["status"] != "completed":
            return "summarize"
        analysis = state["analysis"]
        # 文件已完成但缺少计划是内部状态错误，不能猜测是否应该联网。
        if not analysis or not analysis.get("plan"):
            raise ValueError("需求分析未生成可执行计划。")
        # 搜索依赖文件内容时，在文件成功后继续网页分支。
        if analysis["plan"]["execution_order"] == "file_then_web":
            return "web"
        # 仅文件计划已取得文件结果，可以进入汇总。
        return "summarize"

    @staticmethod
    def _route_after_skill(state: MaterialCollectionState) -> str:
        """技能处理失败则停止；成功后按是否已有大纲决定是否汇总。"""
        # 技能读取或处理失败时保留中断状态，不继续生成结果。
        if state["status"] == "interrupted":
            return END
        plan = state["analysis"]["plan"]
        # 技能提供指导，资料需求仍按原计划执行。
        if plan["source_mode"] == "web":
            return "web"
        if plan["source_mode"] == "file" or plan["execution_order"] == "file_then_web":
            return "file"
        if plan["source_mode"] == "both":
            return "parallel"
        # 技能首稿可能已经生成大纲；否则技能要点还需进入汇总。
        return "finalize" if state["outline"] else "summarize"

    async def _skill_first_outline(self, question: str, instructions: str, skill_id: str) -> dict:
        """将同一份分页文案映射到前端大纲、汇总和可续接的来源编号。"""
        copy = await self._summary.prepare_skill_outline(question, instructions)
        slides = []
        inputs = []
        merged = []
        for page in copy.slides:
            bullets = []
            for content in page.bullets:
                # 同一技能可为多个话题起草，每条新内容单独编号。
                point_id = f"skill:{uuid4().hex}"
                inputs.append(MaterialInputPoint(point_id=point_id, content=content,
                    references=[MaterialReference(kind="skill", source_id=skill_id)]))
                bullets.append(OutlineBullet(content=content, point_ids=[point_id]))
                merged.append(MaterialMergedPoint(content=content, point_ids=[point_id]))
            slides.append(OutlineSlide(role="content", title=page.title, bullets=bullets))
        outline = PresentationOutline(title=copy.title, slides=slides)
        publish_outline_preview(inputs, prepared=outline)
        serialized = [p.model_dump() for p in inputs]
        logger.info("event=skill_outline_ready slides=%d points=%d", len(slides), len(inputs))
        return {"skill_inputs": serialized, "summary_inputs": serialized, "outline": outline.model_dump(),
                "summary": MaterialSummary(points=merged, issues=[]).model_dump(exclude={"outline"})}

    async def _collect_skill(self, state: MaterialCollectionState) -> dict:
        """按已校验的目录编号读取技能，生成带来源的本轮要点。读取或模型失败时保留上轮资料。"""
        notify_progress("skill")
        plan = (state["analysis"] or {})["plan"]
        skill_id = plan["skill_id"]
        try:
            if self._read_skill is None:
                raise ValueError("缺少技能读取工具。")
            skill = await self._read_skill.ainvoke({"skill_id": skill_id})
            first_turn = not (state["prior_inputs"] or state["prior_outline"])
            if first_turn and plan["source_mode"] == "existing" and not visual_kind(state["question"]):
                return await self._skill_first_outline(self._turn_question(state), skill["content"], skill_id)
            notes = await self._summary.prepare_skill_notes(self._turn_question(state), skill["content"])
            # 来源仍关联同一技能，新增要点各自拥有独立编号。
            inputs = [{"point_id": f"skill:{uuid4().hex}", "content": note,
                       "references": [{"kind": "skill", "source_id": skill_id, "block_ids": []}]}
                      for note in notes]
            return {"skill_inputs": inputs}
        except Exception as error:
            logger.error("event=outline_skill_failed skill=%s location=%s", skill_id, safe_error_location(error))
            return {"status": "interrupted", "message": "领域技能准备大纲资料失败，请重试。",
                    "outline": state["prior_outline"], "summary_inputs": state["prior_inputs"]}

    async def _collect_parallel(self, state: MaterialCollectionState, config: RunnableConfig) -> dict:
        """并发收集两个独立来源，等待两者结束后汇总。"""
        web, file = await asyncio.gather(self._collect_web(state, config), self._file.collect(state))
        result = {**web, **file}
        if web.get("status") == "interrupted" or file.get("status") == "interrupted":
            result.update(status="interrupted", message="资料处理未完成，请检查日志。")
        return result

    async def _collect_web(self, state: MaterialCollectionState, config: RunnableConfig) -> dict:
        """先收集网页，不让网页子图提前询问；子图编号独立于上层编号。"""
        task_id = config["configurable"]["thread_id"]
        try:
            # 只有本轮提供的地址能触发直接读取，主题名称只用于帮助生成搜索词。
            question = state["question"]
            if state["prior_topic"]:
                topic = state["prior_topic"]
                for item in provided_web_candidates(topic):
                    topic = topic.replace(item["url"], "")
                question = f"本轮主题：{topic}\n用户要求：{question}"
            file = state["file"]
            analysis = state["analysis"]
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
        """合并跨轮要点并生成当轮大纲，来源目标与获取故障记入报告。"""
        web = state["web"]
        file = FileExtraction.model_validate(state["file"]) if state["file"] else None
        points = self._collected_points(state, file)
        partial_inputs = [item.model_dump() for item in points]
        if not points:
            return self._empty_points_result(state, file)
        notify_progress("summarize")
        publish_outline_preview(points)
        try:
            summary = await self._summary.summarize(question=self._turn_question(state), points=points,
                final=True, target_count=self._source_target(state), use_current=state["use_current"])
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
        """没有可用要点时保留原中断原因，区分网页和文件失败。"""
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
        """已知模型失败可回退草稿；未知异常只保留原始要点。"""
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
        """沿用旧编号。同一网页跨轮重新提炼时追加新要点，保留不同内容。"""
        points = [MaterialInputPoint.model_validate(item) for item in state["prior_inputs"]]
        web = state["web"]
        additions = web_summary_points(extractions=web["page_extractions"]) if web else []
        additions.extend(MaterialInputPoint.model_validate(item) for item in state.get("skill_inputs", []))
        if file and state["file_source_id"]:
            additions.extend(file_summary_points(extraction=file, source_id=state["file_source_id"], allow_partial=True))
        if not points:
            return additions
        used_ids = {point.point_id for point in points}
        seen = {(ref.kind, ref.source_id, point.content) for point in points for ref in point.references}
        for point in additions:
            reference = point.references[0]
            key = (reference.kind, reference.source_id, point.content)
            if point.references[0].kind in {"web", "skill"} and key in seen:
                continue
            if point.point_id in used_ids:
                point.point_id += f":{len(points) + 1}"
            points.append(point)
            used_ids.add(point.point_id)
            seen.add(key)
        return points

    @staticmethod
    def _source_target(state: MaterialCollectionState) -> int:
        """只使用指定文件或网页时，以请求提供的资料数为目标。"""
        analysis = state["analysis"] or {}
        plan = analysis.get("plan") or {}
        if plan.get("source_mode") in {"file", "existing"}:
            return 1
        if state["web"] and state["web"].get("provided_urls_only"):
            supplied = provided_web_candidates(state["question"])
            return max(1, len(supplied)) + int(plan.get("source_mode") == "both")
        return state["target_count"]

    @staticmethod
    def _covers_requested_sources(state: MaterialCollectionState, sources: Set[tuple[str, str]]) -> bool:
        """明确指定的文件及网址应各有引用，补充链接不能替代指定资料。"""
        plan = (state["analysis"] or {}).get("plan") or {}
        mode = plan.get("source_mode")
        if mode in {"file", "both"} and state["file_source_id"] and ("file", state["file_source_id"]) not in sources:
            return False
        if mode == "both" and not any(kind == "web" for kind, _ in sources):
            return False
        web = state["web"]
        if not web or not web.get("provided_urls_only"):
            return True
        requested = {item["url"] for item in provided_web_candidates(state["question"])}
        cited_urls = {url for page in web["pages"] if ("web", page["candidate_id"]) in sources
                      for url in (page["requested_url"], page["final_url"])}
        return requested <= cited_urls

    @staticmethod
    def _finalize(state: MaterialCollectionState) -> dict:
        """先生成客观报告，再根据大纲和中断状态决定是否询问。"""
        report = ConversationWorkflow._build_report(state)
        if state["outline"]:
            return ConversationWorkflow._finalize_outline(state, report)
        if state["status"] == "interrupted":
            return {"report": report, "waiting_question": None}
        return ConversationWorkflow._question_for_missing_outline(state, report)

    @staticmethod
    def _build_report(state: MaterialCollectionState) -> dict:
        """合并文件、网页及来源覆盖问题；来源数由实际引用计算。"""
        summary = state["summary"]
        referenced = {p for item in (summary or {}).get("points", []) for p in item["point_ids"]}
        sources = {(ref["kind"], ref["source_id"]) for item in state["summary_inputs"]
                   if item["point_id"] in referenced for ref in item["references"]}
        issues = list((summary or {}).get("issues", []))
        target = ConversationWorkflow._source_target(state)
        web = state["web"]
        file = state["file"]
        web_report = web.get("report") if web else None
        if web_report:
            issues.extend({"type": "content_gap", "message": issue["message"], "point_ids": []}
                          for issue in web_report["issues"]
                          if issue["type"] in {"followup_unread", "webpage_read_failed", "search_failed",
                                              "search_partially_failed", "workflow_failed", "review_timeout", "review_unfinished"})
        if file and file.get("report") and file["status"] != "completed":
            issues.append({"type": "content_gap", "message": file["report"]["message"], "point_ids": []})
        if state["status"] == "interrupted" and state["outline"]:
            issues.append({"type": "content_gap", "message": state["message"], "point_ids": []})
        if state["outline"] and not ConversationWorkflow._covers_requested_sources(state, sources):
            issues.append({"type": "source_requirement", "message": "本版大纲尚未覆盖全部指定资料。", "point_ids": []})
        return {"web": web["report"] if web else None,
                "file": file["report"] if file else None,
                "source_count": len(sources) if state["outline"] or state["status"] != "interrupted" else None,
                "target_source_count": target, "issues": issues}

    @staticmethod
    def _finalize_outline(state: MaterialCollectionState, report: dict) -> dict:
        """区分正常大纲、模型回退草稿和未完成的行动计划。"""
        outline_error = state["outline_error"]
        if outline_error:
            reason = {"model_timeout": "超时", "model_connection": "连接失败",
                      "output_too_long": "输出超限"}.get(outline_error, "失败")
            return {"status": "interrupted", "message": f"模型整理{reason}，已按提炼顺序生成带来源的草稿。",
                    "report": report, "waiting_question": None}
        # 开放搜索的读取失败与数量差额留在报告中。只有明确要求的资料缺失才提醒用户。
        message = "大纲已生成。"
        if any(issue["type"] == "source_requirement" for issue in report["issues"]):
            message = "大纲已生成，部分指定资料尚未覆盖。"
        return {"status": "completed", "message": message, "report": report, "waiting_question": None}

    @staticmethod
    def _question_for_missing_outline(state: MaterialCollectionState, report: dict) -> dict:
        """没有大纲且未中断时，构造可继续补充资料的问题。"""
        summary = state["summary"]
        issues = report["issues"]
        options = ["provide_materials"]
        if summary and summary["points"]:
            options.append("use_current")
        options.append("end_conversation")
        details = ["本轮没有形成可用大纲。"]
        details.extend(item["message"] for item in issues[:3])
        question = {"question_id": uuid4().hex, "question": "本轮暂无可用大纲，可以继续补充资料。",
                    "reason": " ".join(details)[:1000],
                    "options": options, "allow_free_text": False}
        return {"status": "awaiting_user", "message": "本轮暂无可用大纲，可在下一轮补充资料。", "report": report, "question_kind": "materials", "outline": None,
                "waiting_question": question}

    @staticmethod
    def _route_finalized(state: MaterialCollectionState) -> str:
        """资料不足时询问；充分或中断则结束。"""
        # finalize 已创建待回答问题时进入 ask；否则无需用户选择，直接结束本轮。
        if state["waiting_question"]:
            return "ask"
        return END

    @staticmethod
    def _route_answer(state: MaterialCollectionState) -> str:
        """澄清后重新分析；选择使用现有资料后重新汇总并生成大纲。"""
        # running 表示用户选择继续：使用现有资料则汇总，否则用补充内容重新分析。
        if state["status"] == "running":
            return "summarize" if state["use_current"] else "analyze"
        # 等待外部补充资料或用户结束任务时，本轮图不再执行其他节点。
        return END

    @staticmethod
    def _ask(state: MaterialCollectionState) -> dict:
        data = state["waiting_question"]
        if not data:
            raise ValueError("没有等待回答的问题。")
        answer = ask_user(UserQuestion(**{**data, "options": tuple(data["options"])}))
        # 需求澄清的自由回答补入问题，再让路由回到分析节点。
        if state["question_kind"] == "clarification":
            # 点击选项只确定范围。原任务恢复和聊天框续轮遵守相同的正文规则。
            return {"user_message": "" if answer in data["options"] else answer,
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

    @log_operation("workflow.material_collection_answer")
    async def answer(self, *, thread_id: str, question_id: str, answer: str) -> MaterialCollectionState:
        """恢复等待中的问题；补充资料后的实际处理尚未接入。"""
        config: RunnableConfig = {"configurable": {"thread_id": thread_id}}
        snapshot = await self._graph.aget_state(config)
        question = snapshot.values.get("waiting_question")
        if "ask" not in snapshot.next or not question:
            raise ValueError("任务不存在或没有等待中的问题。")
        if question["question_id"] != question_id:
            raise ValueError("问题编号不匹配。")
        result = dict(await self._graph.ainvoke(Command(resume={"question_id": question_id, "answer": answer}), config=config))
        result.pop("__interrupt__", None)
        result["file_content"] = None
        return cast(MaterialCollectionState, result)
