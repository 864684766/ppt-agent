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
from models.materials.request_analysis import OutlineSkillChoice, RequestAnalysis, RequestAnalysisResult

logger = logging.getLogger(__name__)


class RequestAnalysisAgent:
    """借用调用方的模型和提示词，输出经过结构校验的计划建议。"""

    def __init__(self, *, model: BaseChatModel, prompt: str, skill_prompt: str,
                 list_skills: BaseTool | None = None) -> None:
        self._list_skills = list_skills
        self._chat_model = model
        self._model = model.with_structured_output(RequestAnalysis, method="json_mode")
        self._prompt, _, self._recovery_prompt = prompt.partition("## 结构化输出重试")
        self._skill_prompt = skill_prompt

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
            if not isinstance(result, RequestAnalysis) or result.skill_id is not None:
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
            # 技能指导与资料来源是两个判断，用户要求网页或文件时仍要执行对应来源。
            uses_external_sources = result.source_mode in {"web", "file", "both"}
            needs_skill_draft = (result.source_mode == "existing" and result.topic_relation == "new"
                                 and not result.user_quotes)
            # 续轮即使已有大纲，只要用户给出新数据要求计算，也需要重新匹配技能。
            calculate = result.needs_calculation and result.source_mode == "existing"
            if not result.clarification and (uses_external_sources or needs_skill_draft or calculate):
                # 新主题也可借助领域技能起草，续编已有资料时直接汇总。
                # 来源和主题已确定后才查目录，普通问答和追问可省去一次模型调用。
                result.skill_id = await self._match_outline_skill(message=message, topic=result.topic)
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

    @log_operation("agent.RequestAnalysisAgent._match_outline_skill")
    async def _match_outline_skill(self, *, message: str, topic: str) -> str | None:
        """用工作流提供的对话请求 message 和意图分析确定的主题 topic 匹配目录。

        返回本轮技能编号，无匹配时返回 None。目录外编号或无效响应会报错。
        """
        if self._list_skills is None:
            return None
        listing = await self._list_skills.ainvoke({})
        candidates = {item["skill_id"]: item["description"] for item in listing["items"]}
        if not candidates:
            return None
        # 提示词只展示期望的答案。完整 Schema 容易被模型照抄，返回值仍由 LangChain 校验。
        selector = self._chat_model.with_structured_output(OutlineSkillChoice, method="json_mode")
        choice = await selector.ainvoke([("system", self._skill_prompt), ("human", json.dumps(
            # 资料样本用于上一步判断是否需要补充资料，选技能时只传请求、主题和目录。
            {"message": message, "本轮主题": topic, "本轮技能目录": candidates}, ensure_ascii=False))])
        if not isinstance(choice, OutlineSkillChoice):
            raise ValueError("模型未返回有效的技能选择。")
        if choice.skill_id is None:
            return None
        if choice.skill_id not in candidates:
            raise ValueError("技能不在本轮目录中。")
        return choice.skill_id
