"""分析用户需求并提出资料处理计划；不执行搜索、读取或询问。"""

import json
import logging
from typing import Literal
from langchain_core.language_models import BaseChatModel
from langchain_core.exceptions import OutputParserException
from langchain_openai.chat_models.base import OpenAIConnectionError, OpenAITimeoutError
from pydantic import ValidationError
from diagnostics.operation_logging import log_operation, safe_error_location
from models.materials.request_analysis import RequestAnalysis, RequestAnalysisResult

logger = logging.getLogger(__name__)


class RequestAnalysisAgent:
    """借用调用方的模型和提示词，输出经过结构校验的计划建议。"""

    def __init__(self, *, model: BaseChatModel, prompt: str) -> None:
        self._chat_model = model
        self._model = model.with_structured_output(RequestAnalysis, method="json_mode")
        self._prompt, _, self._recovery_prompt = prompt.partition("## 来源选择恢复")

    @log_operation("agent.request_analysis")
    async def analyze(self, *, message: str, has_file: bool, allow_web: bool | None = None,
                      previous_points: tuple[str, ...] = ()) -> RequestAnalysisResult:
        """分析用户消息和附件事实；allow_web=False是调用方明确禁止联网的约束。

        失败返回安全分类且plan为None；取消仍向上传递。模型理解用户意图仍需评估。
        """
        if not isinstance(message, str) or not message.strip() or type(has_file) is not bool or (allow_web is not None and type(allow_web) is not bool):
            return RequestAnalysisResult(status="failed", plan=None, error_code="invalid_input", message="需求分析输入无效，请检查消息和资料选项。")
        payload = {"message": message, "has_file": has_file, "allow_web": allow_web,
                   "previous_point_count": len(previous_points), "previous_point_samples": [p[:300] for p in previous_points[:8]]}
        try:
            messages = [("system", self._prompt), ("human", json.dumps(payload, ensure_ascii=False))]
            try:
                result = await self._model.ainvoke(messages)
            except OutputParserException as error:
                logger.warning("event=request_analysis_format_retry error_location=%s", safe_error_location(error))
                if not self._recovery_prompt.strip():
                    raise
                reply = await self._chat_model.ainvoke([("system", self._recovery_prompt), messages[1]])
                result = self._read_recovered_plan(reply.text)
            if not isinstance(result, RequestAnalysis):
                raise ValueError("模型未返回有效需求分析计划。")
            if not has_file and result.source_mode in {"file", "both"} and not result.needs_clarification:
                raise ValueError("计划需要未提供的文件。")
            if result.source_mode == "existing" and (not previous_points or has_file):
                raise ValueError("本轮无法仅使用历史资料。")
            if allow_web is False and result.source_mode in {"web", "both"}:
                raise ValueError("计划违反联网限制。")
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

    @staticmethod
    def _read_recovered_plan(text: str) -> RequestAnalysis:
        """读取明确的最终选择；无有效选项时由调用方报告分析失败。"""
        lines = [line.strip() for line in text.splitlines() if line.strip() and line.strip() != "```"]
        if len(lines) >= 2 and lines[-2] == "ask":
            return RequestAnalysis(source_mode="undetermined", execution_order="undetermined",
                needs_clarification=True, clarification=lines[-1], reason="需要补充处理条件。")
        choice = lines[-1].strip("`* ") if lines else ""
        orders = {"existing": "single", "web": "single", "file": "single",
                  "parallel": "parallel", "file_then_web": "file_then_web"}
        if choice not in orders:
            raise ValueError("恢复结果未选择有效资料来源。")
        return RequestAnalysis.model_validate({"source_mode": "both" if choice in {"parallel", "file_then_web"} else choice,
            "execution_order": orders[choice], "needs_clarification": False, "clarification": None,
            "reason": "已根据资料和本轮要求选择来源。"})
