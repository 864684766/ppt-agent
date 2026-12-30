"""分析用户需求并提出资料处理计划；不执行搜索、读取或询问。"""

import json
import logging
from datetime import date
from typing import Literal
from langchain_core.tools import BaseTool
from langchain_core.language_models import BaseChatModel
from langchain_core.exceptions import OutputParserException
from langchain_openai.chat_models.base import OpenAIConnectionError, OpenAITimeoutError
from pydantic import ValidationError
from diagnostics.operation_logging import log_operation, safe_error_location
from models.materials.request_analysis import RequestAnalysis, RequestAnalysisResult

logger = logging.getLogger(__name__)


def _invalid_plan_fields(error: Exception) -> list[str]:
    """从解析异常的原因中提取已知字段名，仅供失败日志定位。无字段信息时返回空列表。"""
    cause = error.__cause__ if isinstance(error, OutputParserException) else error
    if not isinstance(cause, ValidationError):
        return []
    # 只保留契约定义的顶层字段，不返回模型原文、输入值或校验异常文本。
    locations = (issue["loc"] for issue in cause.errors(include_input=False, include_context=False))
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
    """借用调用方的模型和提示词，输出经过结构校验的计划建议。"""

    def __init__(self, *, model: BaseChatModel, prompt: str,
                 list_skills: BaseTool | None = None) -> None:
        """借用模型、需求提示词和可选的目录工具。未注入工具时仅允许无技能计划。"""
        self._list_skills = list_skills
        self._model = model.with_structured_output(RequestAnalysis, method="json_mode")
        # json_mode 约束 JSON 输出。把同一模型类生成的字段定义提前交给模型，返回时由 LangChain 调用 Pydantic 校验。
        schema = json.dumps(RequestAnalysis.model_json_schema(), ensure_ascii=False, separators=(",", ":"))
        self._prompt = f"{prompt.strip()}\n返回符合下列 JSON Schema 的单个对象：\n{schema}"

    @log_operation("agent.RequestAnalysisAgent.analyze")
    async def analyze(self, *, message: str, has_file: bool, allow_web: bool | None = None,
                      previous_points: tuple[str, ...] = ()) -> RequestAnalysisResult:
        """分析用户消息和附件事实；allow_web=False是调用方明确禁止联网的约束。

        失败返回安全分类且plan为None；取消仍向上传递。模型理解用户意图仍需评估。
        """
        if not isinstance(message, str) or not message.strip() or type(has_file) is not bool or (allow_web is not None and type(allow_web) is not bool):
            return RequestAnalysisResult(status="failed", plan=None, error_code="invalid_input", message="需求分析输入无效，请检查消息和资料选项。")
        payload = {"message": message, "has_file": has_file, "allow_web": allow_web,
                   "previous_point_count": len(previous_points), "previous_point_samples": [p[:300] for p in previous_points[:8]]}
        # 主题会影响后续搜索。提供本地日期作为解释相对年份的依据，保留原话供引用核对。
        payload["current_date"] = date.today().isoformat()
        try:
            # 目录编号可能与技能名不同。只发送选择所需的元数据。
            skills = {}
            if self._list_skills is not None:
                listing = await self._list_skills.ainvoke({})
                skills = {item["skill_id"]: {"name": item["name"], "description": item["description"]}
                          for item in listing["items"]}
            payload["skills"] = skills
            request = ("human", json.dumps(payload, ensure_ascii=False))
            # 每次分析只请求一次。解析失败交给下方统一错误处理，不继续执行工具。
            result = await self._model.ainvoke([("system", self._prompt), request])

            # 真实技能目录、附件和联网约束由宿主提供，无法仅靠静态字段定义判断。
            if result.skill_id is not None and result.skill_id not in skills:
                raise ValueError("技能未经目录确认。")
            result = _apply_source_constraints(result, has_file=has_file, allow_web=allow_web)
        except Exception as error:
            # 安全日志只包含类型和位置；不输出消息、提示词或模型原文。
            logger.error("event=request_analysis_failed fields=%s error_location=%s",
                         _invalid_plan_fields(error), safe_error_location(error))
            code: Literal["model_timeout", "model_connection", "invalid_plan", "analysis_failed"]
            if isinstance(error, OpenAITimeoutError):
                code, message = "model_timeout", "需求分析超时，请稍后重试。"
            elif isinstance(error, OpenAIConnectionError):
                code, message = "model_connection", "需求分析连接失败，请检查服务后重试。"
            elif isinstance(error, (OutputParserException, ValidationError, ValueError)):
                code, message = "invalid_plan", "需求分析结果无效，请重试。"
            else:
                code, message = "analysis_failed", "需求分析失败，请检查服务日志。"
            return RequestAnalysisResult(status="failed", plan=None, error_code=code, message=message)
        return RequestAnalysisResult(status="completed", plan=result, error_code=None, message="需求分析完成。")
