"""分析用户需求并提出资料处理计划；不执行搜索、读取或询问。"""

import json
import logging
from typing import Literal
from langchain_core.tools import BaseTool
from langchain_core.language_models import BaseChatModel
from langchain_core.exceptions import OutputParserException
from langchain_openai.chat_models.base import OpenAIConnectionError, OpenAITimeoutError
from pydantic import ValidationError
from diagnostics.operation_logging import log_operation, safe_error_location
from models.materials.request_analysis import OutlineSkillChoice, RequestAnalysis, RequestAnalysisResult

logger = logging.getLogger(__name__)


class RequestAnalysisAgent:
    """借用调用方的模型和提示词，输出经过结构校验的计划建议。"""

    def __init__(self, *, model: BaseChatModel, prompt: str, skill_prompt: str,
                 list_skills: BaseTool | None = None) -> None:
        self._list_skills = list_skills
        self._chat_model = model
        self._model = model.with_structured_output(RequestAnalysis, method="json_mode")
        self._prompt, _, self._recovery_prompt = prompt.partition("## 来源选择恢复")
        self._skill_prompt = skill_prompt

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
            skill_plan = await self._match_outline_skill(payload)
            request = ("human", json.dumps(payload, ensure_ascii=False))
            try:
                result = await self._model.ainvoke([("system", self._prompt), request])
            except OutputParserException as error:
                # 仅解析失败才恢复一次。没有历史要点也可能有本轮正文，不需要重新选择来源。
                logger.warning("event=request_analysis_format_retry error_location=%s", safe_error_location(error))
                if not self._recovery_prompt.strip():
                    raise
                reply = await self._chat_model.ainvoke([("system", self._recovery_prompt), request])
                result = self._read_recovered_plan(reply.text)

            # 模型判断内容是否足够，程序只检查技能、附件和联网的执行边界。
            if not isinstance(result, RequestAnalysis) or result.source_mode == "skill":
                raise ValueError("计划无效或技能未经目录确认。")
            if not has_file and result.source_mode in {"file", "both"}:
                result = RequestAnalysis(source_mode="undetermined", topic_relation=result.topic_relation,
                                         clarification="请上传本轮需要使用的文件。")
            elif allow_web is False and result.source_mode in {"web", "both"}:
                result = RequestAnalysis(source_mode="undetermined", topic_relation=result.topic_relation,
                                         clarification="当前禁止联网，请提供需要补充的资料。")
            elif has_file and result.source_mode == "existing":
                result = RequestAnalysis(source_mode="undetermined", topic_relation=result.topic_relation,
                                         clarification="需要使用本轮上传的文件吗？")
            # 技能指导与资料来源是两个判断，用户要求网页或文件时仍要执行对应来源。
            if skill_plan and result.source_mode in {"existing", "web", "file", "both"}:
                result.skill_id = skill_plan.skill_id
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

    @log_operation("agent.match_outline_skill")
    async def _match_outline_skill(self, payload: dict) -> RequestAnalysis | None:
        """每轮列举当前技能，按任务目的与领域匹配。明确的来源要求交给资料工作流。"""
        if self._list_skills is None:
            return None
        listing = await self._list_skills.ainvoke({})
        candidates = {item["skill_id"]: item["description"] for item in listing["items"]}
        if not candidates:
            return None
        # 提示词只展示期望的答案。完整 Schema 容易被模型照抄，返回值仍由 LangChain 校验。
        selector = self._chat_model.with_structured_output(OutlineSkillChoice, method="json_mode")
        choice = await selector.ainvoke([("system", self._skill_prompt), ("human", json.dumps(
            {**payload, "本轮技能目录": candidates}, ensure_ascii=False))])
        if not isinstance(choice, OutlineSkillChoice):
            raise ValueError("模型未返回有效的技能选择。")
        if choice.skill_id is None:
            return None
        if choice.skill_id not in candidates:
            raise ValueError("技能不在本轮目录中。")
        return RequestAnalysis(source_mode="skill", skill_id=choice.skill_id,
                               execution_order="single", clarification=None)

    @staticmethod
    def _read_recovered_plan(text: str) -> RequestAnalysis:
        """读取明确的最终选择；无法识别时询问用户。"""
        lines = [line.strip() for line in text.splitlines() if line.strip() and line.strip() != "```"]
        if lines and lines[0] == "chat" and len(lines) > 1:
            # 格式恢复提示约定首行是模式，其余行是给用户的回复。保留多行正文的换行。
            return RequestAnalysis(source_mode="chat", reply="\n".join(lines[1:]))
        if len(lines) >= 2 and lines[-2] == "ask":
            return RequestAnalysis(source_mode="undetermined", execution_order="undetermined",
                clarification=lines[-1])
        # 恢复模式的 existing 后可附逐行摘录，沿用正常流程的原文校验。
        if lines and lines[0] == "existing":
            return RequestAnalysis(source_mode="existing", user_quotes=lines[1:])
        choice = lines[-1].strip("`* ") if lines else ""
        orders = {"web": "single", "file": "single",
                  "parallel": "parallel", "file_then_web": "file_then_web"}
        if choice not in orders:
            return RequestAnalysis(source_mode="undetermined", clarification="请说明希望整理的内容或资料来源。")
        return RequestAnalysis.model_validate({"source_mode": "both" if choice in {"parallel", "file_then_web"} else choice,
            "execution_order": orders[choice], "clarification": None})
