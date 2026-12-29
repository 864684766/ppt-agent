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


class RequestAnalysisAgent:
    """借用调用方的模型和提示词，输出经过结构校验的计划建议。"""

    def __init__(self, *, model: BaseChatModel, prompt: str,
                 list_skills: BaseTool | None = None) -> None:
        """借用模型、需求提示词和可选的目录工具。未注入工具时仅允许无技能计划。"""
        self._list_skills = list_skills
        self._model = model.with_structured_output(RequestAnalysis, method="json_mode")
        self._prompt, _, self._recovery_prompt = prompt.partition("## 结构化输出重试")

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
            # 目录编号可能与技能名不同。只发送选择所需的元数据，格式重试复用同一份目录。
            skills = {}
            if self._list_skills is not None:
                listing = await self._list_skills.ainvoke({})
                skills = {item["skill_id"]: {"name": item["name"], "description": item["description"]}
                          for item in listing["items"]}
            payload["skills"] = skills
            request = ("human", json.dumps(payload, ensure_ascii=False))
            try:
                result = await self._model.ainvoke([("system", self._prompt), request])
            except OutputParserException as error:
                # 重试使用同一结构及业务规则，保留主题关系、来源和澄清字段的完整约束。
                logger.warning("event=request_analysis_format_retry error_location=%s", safe_error_location(error))
                if not self._recovery_prompt.strip():
                    raise
                result = await self._model.ainvoke([("system", self._prompt + self._recovery_prompt), request])

            # 模型判断内容是否足够，程序只检查技能、附件和联网的执行边界。
            if not isinstance(result, RequestAnalysis) or (result.skill_id is not None and result.skill_id not in skills):
                raise ValueError("计划无效或技能未经目录确认。")
            if not has_file and result.source_mode in {"file", "both"}:
                result = RequestAnalysis(source_mode="undetermined", topic_relation=result.topic_relation,
                                         topic=result.topic, clarification="请上传本轮需要使用的文件。")
            elif allow_web is False and result.source_mode in {"web", "both"}:
                result = RequestAnalysis(source_mode="undetermined", topic_relation=result.topic_relation,
                                         topic=result.topic, clarification="当前禁止联网，请提供需要补充的资料。")
            elif has_file and result.source_mode == "existing":
                result = RequestAnalysis(source_mode="undetermined", topic_relation=result.topic_relation,
                                         topic=result.topic, clarification="需要使用本轮上传的文件吗？")
            # 直接答复和澄清优先，避免把尚未执行的选择带入下一轮。
            if result.skill_id and (result.clarification or result.source_mode == "chat"):
                result = result.model_copy(update={"skill_id": None})
        except Exception as error:
            # 安全日志只包含类型和位置；不输出消息、提示词或模型原文。
            logger.error("event=request_analysis_failed error_location=%s", safe_error_location(error))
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
