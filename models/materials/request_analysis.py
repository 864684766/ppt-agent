"""需求分析内部结果；计划由模型提出，执行前仍须由调用方检查用户授权。"""

from typing import Literal
from pydantic import BaseModel, Field, model_validator
from validators.interaction.user_question_validator import MAX_OPTIONS, MAX_OPTION_CHARS


class OutlineSkillChoice(BaseModel):
    """需求分析第一步的内部结果，仅可选择本轮目录中的一个编号。"""
    skill_id: str | None = Field(min_length=1, description="本轮目录中匹配的技能编号，无匹配时必须明确返回 null。")


class RequestAnalysis(BaseModel):
    """资料来源和顺序建议；不是工具调用或已经执行的工作流。"""

    skill_id: str | None = Field(default=None, min_length=1, description="技能计划使用的本次目录编号，其他来源为空。")
    source_mode: Literal["file", "web", "both", "existing", "skill", "chat", "undetermined"] = Field(description="本轮使用文件、网页、两者、已有正文或大纲、领域技能，直接对话或尚不能确定。")
    topic_relation: Literal["new", "continue"] = Field(default="continue", description="new为创建新的大纲主题，continue为继续当前主题或普通对话。")
    user_quotes: list[str] = Field(default_factory=list, description="本轮用户提供的可展示原文片段，排除操作要求和选项，默认空列表。")
    reply: str | None = Field(default=None, min_length=1, description="chat 已能回答的正文，可同时带上后续选择问题。")
    execution_order: Literal["single", "parallel", "file_then_web", "undetermined"] = Field(default="single", description="单一来源、两者并行、先文件后网页或尚不能确定；单一来源由程序补全。")
    options: list[str] = Field(default_factory=list, max_length=MAX_OPTIONS, description="需要用户选择时的候选回答，按展示顺序填写。开放追问默认为空。")
    clarification: str | None = Field(default=None, description="需要用户回答的问题，无需询问时可省略。")

    @model_validator(mode="before")
    @classmethod
    def fill_execution_order(cls, value: object) -> object:
        """单一来源和待澄清的顺序可以确定；双来源仍需模型判断。"""
        if not isinstance(value, dict) or "execution_order" in value:
            return value
        source_mode = value.get("source_mode")
        if source_mode in {"file", "web", "existing", "skill", "chat"}:
            return {**value, "execution_order": "single"}
        if source_mode == "undetermined":
            return {**value, "execution_order": "undetermined"}
        return value

    @model_validator(mode="after")
    def validate_plan(self) -> "RequestAnalysis":
        """拒绝前后矛盾的计划；不会因此证明模型理解正确。"""
        if self.source_mode == "skill" and self.skill_id is None:
            raise ValueError("技能来源必须提供技能编号。")
        if (self.source_mode == "chat") != (self.reply is not None):
            # chat 必须携带回复，其他模式由工作流继续处理。两项不一致时拒绝该计划。
            raise ValueError("直接回复与对话模式必须同时提供。")
        if self.reply is not None and not self.reply.strip():
            # 已完成的正文可以和下一步的选择卡片一起返回。
            raise ValueError("直接回复必须有正文。")
        # 卡片选项直接供用户点击，必须属于本次追问且可区分。
        if self.options and (not self.clarification or len({option.strip() for option in self.options}) != len(self.options)
                             or any(not option.strip() or len(option) > MAX_OPTION_CHARS for option in self.options)):
            raise ValueError("澄清选项必须属于本次问题，文字有效且不重复。")
        valid = {"chat": {"single"}, "skill": {"single"}, "file": {"single"}, "web": {"single"}, "existing": {"single"}, "both": {"parallel", "file_then_web"},
                 "undetermined": {"undetermined"}}
        if self.execution_order not in valid[self.source_mode]:
            raise ValueError("资料来源与执行顺序不匹配。")
        if self.clarification is not None and not self.clarification.strip():
            raise ValueError("澄清问题不能是空白。")
        if self.source_mode == "undetermined" and not self.clarification:
            raise ValueError("来源未确定时必须询问。")
        return self


class RequestAnalysisResult(BaseModel):
    """分析调用的内部结果；失败时无计划，不能继续执行资料分支。"""

    status: Literal["completed", "failed"] = Field(description="completed表示计划有效；failed表示分析未完成。")
    plan: RequestAnalysis | None = Field(description="成功的计划；失败时为null。")
    error_code: Literal["invalid_input", "model_timeout", "model_connection", "invalid_plan", "analysis_failed"] | None = Field(description="失败分类；成功时为null。")
    message: str = Field(min_length=1, description="安全中文提示，不包含原始异常或用户数据。")
