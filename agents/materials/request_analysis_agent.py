"""主 Agent 单次判断需求，读取选定技能入口或返回普通资料计划。"""

import json
import logging
from datetime import date
from typing import Literal
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolCall
from langchain_core.tools import BaseTool, ToolException
from langchain_openai.chat_models.base import OpenAIConnectionError, OpenAITimeoutError
from pydantic import ValidationError
from diagnostics.operation_logging import log_operation, safe_error_location
from models.skills.skill_decision import SkillActivation
from models.skills.read_skill_contract import ReadSkillOutput
from models.materials.request_analysis import RequestAnalysis, RequestAnalysisResult

logger = logging.getLogger(__name__)


def _invalid_plan_fields(error: Exception) -> list[str]:
    """从字段校验异常中提取已知字段名，仅供失败日志定位。无字段信息时返回空列表。"""
    if not isinstance(error, ValidationError):
        return []
    # 只保留契约定义的顶层字段，不返回模型原文、输入值或校验异常文本。
    locations = (issue["loc"] for issue in error.errors(include_input=False, include_context=False))
    return sorted({loc[0] for loc in locations if loc and loc[0] in RequestAnalysis.model_fields})


def _apply_source_constraints(plan: RequestAnalysis, *, has_file: bool, allow_web: bool | None) -> RequestAnalysis:
    """用本轮附件和联网设置检查来源。保留已有追问，来源不可用时返回新的澄清计划。"""
    # 已有问题或直接答复会先交给用户，此时无需准备资料。
    if plan.clarification or plan.source_mode == "chat":
        return plan
    if not has_file and plan.source_mode in {"file", "both"}:
        question = "请上传本轮需要使用的文件。"
    elif allow_web is False and plan.source_mode in {"web", "both"}:
        question = "当前禁止联网，请提供需要补充的资料。"
    elif has_file and plan.source_mode == "existing":
        question = "需要使用本轮上传的文件吗？"
    else:
        return plan
    # 仅保留主题上下文，等待回答后重新规划来源与技能。
    return RequestAnalysis(source_mode="undetermined", topic_relation=plan.topic_relation,
                           topic=plan.topic, clarification=question)


class RequestAnalysisAgent:
    """根据本轮目录和用户要求，处理一次入口读取请求或校验普通计划。"""

    def __init__(self, *, model: BaseChatModel, prompt: str,
                 list_skills: BaseTool, read_skill: BaseTool) -> None:
        """目录由宿主读取，模型只可请求 read_skill。绑定时不执行工具。"""
        self._list_skills = list_skills
        self._read_skill = read_skill
        self._model = model.bind_tools([read_skill])
        # 同一次响应二选一。仅普通计划使用 JSON Schema，不强制工具调用输出 JSON 正文。
        schema = json.dumps(RequestAnalysis.model_json_schema(), ensure_ascii=False, separators=(",", ":"))
        self._prompt = f"{prompt.strip()}\n未调用工具时，按以下 JSON Schema 返回一个对象：\n{schema}"

    async def _load_skill(self, call: ToolCall, skills: dict[str, dict[str, str]]) -> ReadSkillOutput:
        """核对单个工具请求和本轮目录，只返回实际读取的入口。非法参数或读取失败由 analyze 分类。"""
        arguments = call["args"]
        skill_id = arguments.get("skill_id")
        if call["name"] != self._read_skill.name or not isinstance(skill_id, str) or skill_id not in skills:
            raise ValueError("未知工具或技能编号。")
        # 主 Agent 只接受入口。检查通过后才把原始参数交给工具自身的 Schema 校验。
        if arguments.get("resource_path", "SKILL.md") != "SKILL.md":
            raise ValueError("主 Agent 只允许读取 SKILL.md。")
        # 仅区分追踪记录的阶段，模型看到的工具名仍为 read_skill。
        return await self._read_skill.ainvoke(arguments, config={"run_name": "read_skill.entry"})

    @log_operation("agent.RequestAnalysisAgent.analyze")
    async def analyze(self, *, message: str, has_file: bool, allow_web: bool | None = None,
                      previous_points: tuple[str, ...] = ()) -> RequestAnalysisResult | SkillActivation:
        """分析用户消息和附件事实；allow_web=False是调用方明确禁止联网的约束。

        技能入口读取后返回本轮任务与入口快照；普通计划返回 completed。失败返回安全分类，取消向上传递。
        """
        if not isinstance(message, str) or not message.strip() or type(has_file) is not bool or (allow_web is not None and type(allow_web) is not bool):
            return RequestAnalysisResult(status="failed", plan=None, error_code="invalid_input", message="需求分析输入无效，请检查消息和资料选项。")
        task: dict[str, object] = {"message": message, "has_file": has_file, "allow_web": allow_web,
                   "previous_point_count": len(previous_points), "previous_point_samples": [p[:300] for p in previous_points[:8]]}
        # 主题会影响后续搜索。提供本地日期作为解释相对年份的依据，保留原话供引用核对。
        task["current_date"] = date.today().isoformat()
        try:
            # 目录编号可能与技能名不同。只发送选择所需的元数据。
            listing = await self._list_skills.ainvoke({})
            skills = {item["skill_id"]: {"name": item["name"], "description": item["description"]}
                      for item in listing["items"]}
            # 目录只用于主模型选择，避免将其他技能重复发送给技能模型。
            payload = {**task, "skills": skills}
            request = ("human", json.dumps(payload, ensure_ascii=False))
            reply = await self._model.ainvoke([("system", self._prompt), request])
            # 执行前先检查整批调用，禁止多个请求导致部分读取或同时进入其他流程。
            if not isinstance(reply, AIMessage) or reply.invalid_tool_calls or len(reply.tool_calls) > 1:
                raise ValueError("模型返回了无效的工具请求。")
            if reply.tool_calls:
                entry = await self._load_skill(reply.tool_calls[0], skills)
                return SkillActivation(task=task, entry=entry)

            # 没有工具请求时仅解析一次普通计划，继续使用原有对话、澄清和资料分流。
            result = RequestAnalysis.model_validate_json(reply.text)
            result = _apply_source_constraints(result, has_file=has_file, allow_web=allow_web)
        except Exception as error:
            # 安全日志只包含类型和位置；不输出消息、提示词或模型原文。
            logger.error("event=request_analysis_failed fields=%s error_location=%s",
                         _invalid_plan_fields(error), safe_error_location(error))
            code: Literal["model_timeout", "model_connection", "invalid_plan", "skill_read_failed", "analysis_failed"]
            if isinstance(error, OpenAITimeoutError):
                code, message = "model_timeout", "需求分析超时，请稍后重试。"
            elif isinstance(error, OpenAIConnectionError):
                code, message = "model_connection", "需求分析连接失败，请检查服务后重试。"
            elif isinstance(error, ToolException):
                code, message = "skill_read_failed", "技能入口读取失败，请检查技能目录和 SKILL.md。"
            elif isinstance(error, ValueError):
                code, message = "invalid_plan", "需求分析结果无效，请重试。"
            else:
                code, message = "analysis_failed", "需求分析失败，请检查服务日志。"
            return RequestAnalysisResult(status="failed", plan=None, error_code=code, message=message)
        return RequestAnalysisResult(status="completed", plan=result, error_code=None, message="需求分析完成。")
