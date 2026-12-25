"""需求分析内部结果；计划由模型提出，执行前仍须由调用方检查用户授权。"""

from typing import Literal
from pydantic import BaseModel, Field, model_validator
from validators.interaction.user_question_validator import MAX_OPTIONS, MAX_OPTION_CHARS


class OutlineSkillChoice(BaseModel):
    """技能匹配的内部结果，仅可选择本轮目录中的一个编号。"""
    skill_id: str | None = Field(min_length=1, description="本轮目录中匹配的技能编号，无匹配时必须明确返回 null。")


class RequestAnalysis(BaseModel):
    """资料来源和顺序建议；不是工具调用或已经执行的工作流。"""

    outline_action: Literal["append", "append_many", "extend", "replace"] = Field(
        default="append", description="append 默认新增一页，append_many 为明确要求多页，extend 为指定页补充要点，replace 为重写指定页。")
    target_title: str | None = Field(default=None, min_length=1, description="修改时原样引用唯一的旧页标题，新增时为空。")
    needs_calculation: bool = Field(default=False, description="本轮是否需要按用户数据调用领域技能进行具体计算。")
    skill_id: str | None = Field(default=None, min_length=1, description="技能计划使用的本次目录编号，其他来源为空。")
    source_mode: Literal["file", "web", "both", "existing", "chat", "undetermined"] = Field(description="本轮使用文件、网页、两者、已有正文或大纲、直接对话或尚不能确定。")
    topic_relation: Literal["new", "continue"] = Field(default="continue", description="new 为新主题，continue 为继续当前主题或明确点名的旧主题。")
    topic: str = Field(default="", description="本轮主题名称。点回旧主题时使用历史主题列表中的原名。未确定主题时为空。")
    user_quotes: list[str] = Field(default_factory=list, description="本轮用户提供的可展示原文片段，排除操作要求和选项，默认空列表。")
    reply: str | None = Field(default=None, min_length=1, description="用户明确要求问答或需要作选择时的简短交互正文。")
    execution_order: Literal["single", "parallel", "file_then_web", "undetermined"] = Field(default="single", description="单一来源、两者并行、先文件后网页或尚不能确定；单一来源由程序补全。")
    options: list[str] = Field(default_factory=list, max_length=MAX_OPTIONS, description="需要用户选择时的候选回答，按展示顺序填写。开放追问默认为空。")
    clarification: str = Field(default="", description="需要用户回答的具体问题。无需询问时使用空字符串，省略时也默认为空字符串。")

    @model_validator(mode="before")
    @classmethod
    def fill_execution_order(cls, value: object) -> object:
        """单一来源和待澄清的顺序可以确定；双来源仍需模型判断。"""
        if not isinstance(value, dict) or "execution_order" in value:
            return value
        source_mode = value.get("source_mode")
        # 普通来源沿用字段默认值 single，待澄清的计划单独标记。
        if source_mode == "undetermined":
            return {**value, "execution_order": "undetermined"}
        return value

    @model_validator(mode="after")
    def validate_plan(self) -> "RequestAnalysis":
        """拒绝前后矛盾的计划；不会因此证明模型理解正确。"""
        # 修改必须有明确的旧页目标，具体是否存在由持有大纲的工作流核对。
        if (self.outline_action in {"append", "append_many"}) != (self.target_title is None):
            raise ValueError("仅修改已有页时需要指定原页标题。")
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
        valid = {"chat": {"single"}, "file": {"single"}, "web": {"single"}, "existing": {"single"}, "both": {"parallel", "file_then_web"},
                 "undetermined": {"undetermined"}}
        if self.execution_order not in valid[self.source_mode]:
            raise ValueError("资料来源与执行顺序不匹配。")
        if self.clarification and not self.clarification.strip():
            # 空字符串表示无追问。有内容时必须能展示为实际问题。
            raise ValueError("澄清问题不能只含空白字符。")
        if self.source_mode == "undetermined" and not self.clarification:
            raise ValueError("来源未确定时必须询问。")
        return self


class RequestAnalysisResult(BaseModel):
    """分析调用的内部结果；失败时无计划，不能继续执行资料分支。"""

    status: Literal["completed", "failed"] = Field(description="completed表示计划有效；failed表示分析未完成。")
    plan: RequestAnalysis | None = Field(description="成功的计划；失败时为null。")
    error_code: Literal["invalid_input", "model_timeout", "model_connection", "invalid_plan", "analysis_failed"] | None = Field(description="失败分类；成功时为null。")
    message: str = Field(min_length=1, description="安全中文提示，不包含原始异常或用户数据。")
