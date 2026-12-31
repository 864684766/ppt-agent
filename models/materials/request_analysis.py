"""需求分析内部结果；计划由模型提出，执行前仍须由调用方检查用户授权。"""

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator
from validators.interaction.user_question_validator import MAX_OPTIONS, MAX_OPTION_CHARS


class RequestAnalysis(BaseModel):
    """资料来源和顺序建议；不是工具调用或已经执行的工作流。"""

    # 技能通过工具调用请求，拒绝计划中夹带未定义字段。
    model_config = ConfigDict(extra="forbid")

    outline_action: Literal["append", "append_many", "extend", "replace"] = Field(
        default="append", description="append 默认新增一页，append_many 为明确要求多页，extend 为指定页补充要点，replace 为重写指定页。")
    target_title: str | None = Field(default=None, min_length=1, description="修改时原样引用唯一的旧页标题，新增时为空。")
    source_mode: Literal["file", "web", "both", "existing", "chat", "undetermined"] = Field(description="本轮使用文件、网页、两者、已有正文或大纲、直接对话。缺少关键参数时填 undetermined 并提供 clarification。")
    topic_relation: Literal["new", "continue"] = Field(default="continue", description="new 为新主题，continue 为继续当前主题或明确点名的旧主题。")
    topic: str = Field(default="", description="本轮主题名称。点回旧主题时使用历史主题列表中的原名。未确定主题时为空。")
    user_quotes: list[str] = Field(default_factory=list, description="本轮用户提供的可展示原文片段，排除操作要求和选项，默认空列表。")
    reply: str | None = Field(default=None, min_length=1, description="用户明确要求问答或需要作选择时的简短交互正文。")
    execution_order: Literal["single", "parallel", "file_then_web", "undetermined"] = Field(default="single", description="单一来源、两者并行、先文件后网页或尚不能确定；单一来源由程序补全。")
    options: list[str] = Field(default_factory=list, max_length=MAX_OPTIONS, description="与 clarification 同级的候选回答字符串数组，只列当前问题的互异选项。开放追问可省略。")
    clarification: str = Field(default="", description="顶层问题字符串，每次询问一个关键问题。无需询问时省略或填空字符串。")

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
        """校验资料计划的字段关系，冲突时拒绝整个计划。"""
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
    """对话分析结果，技能决策和失败均无普通资料计划。"""

    status: Literal["completed", "skill_decided", "failed"] = Field(description="completed 表示计划有效，skill_decided 表示技能已提出决策，外部操作未执行，failed 表示分析或读取失败。")
    plan: RequestAnalysis | None = Field(description="仅 completed 携带资料计划，技能决策和失败时为 null。")
    error_code: Literal["invalid_input", "model_timeout", "model_connection", "invalid_plan", "skill_read_failed", "skill_call_limit", "skill_decision_failed", "skill_command_failed", "analysis_failed"] | None = Field(description="失败分类，skill_read_failed 表示入口读取失败，skill_call_limit 表示已用完技能模型预算，skill_command_failed 表示本机命令、依赖或认证失败，skill_decision_failed 表示其他技能决策失败，成功时为 null。")
    message: str = Field(min_length=1, description="安全中文提示，不包含原始异常或用户数据。")
