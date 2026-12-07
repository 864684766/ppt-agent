"""需求分析内部结果；计划由模型提出，执行前仍须由调用方检查用户授权。"""

from typing import Literal
from pydantic import BaseModel, Field, model_validator


class OutlineSkillChoice(BaseModel):
    """需求分析第一步的内部结果，仅可选择本轮目录中的一个编号。"""
    skill_id: str | None = Field(description="可按本轮要求指导大纲的技能编号，没有匹配则为 null。")
    schedule_kind: Literal["week", "day", "phases", "none"] = Field(default="none", description="用户本轮期望的计划周期，普通主题介绍用 none。")


class RequestAnalysis(BaseModel):
    """资料来源和顺序建议；不是工具调用或已经执行的工作流。"""

    schedule_kind: Literal["week", "day", "phases", "none"] | None = Field(default=None, description="本轮交付的行动计划形式：一周、一天、其他周期或阶段、普通介绍。省略时按明确措辞兼容旧计划。")
    skill_id: str | None = Field(default=None, min_length=1, description="技能计划使用的本次目录编号，其他来源为空。")
    source_mode: Literal["file", "web", "both", "existing", "skill", "undetermined"] = Field(description="本轮使用文件、网页、两者、已继承的资料、领域技能，或尚不能确定。")
    execution_order: Literal["single", "parallel", "file_then_web", "undetermined"] = Field(default="single", description="单一来源、两者并行、先文件后网页或尚不能确定；单一来源由程序补全。")
    clarification: str | None = Field(description="需要用户回答的问题；不需要询问时为null。")

    @model_validator(mode="before")
    @classmethod
    def fill_execution_order(cls, value: object) -> object:
        """单一来源和待澄清的顺序可以确定；双来源仍需模型判断。"""
        if not isinstance(value, dict) or "execution_order" in value:
            return value
        source_mode = value.get("source_mode")
        if source_mode in {"file", "web", "existing", "skill"}:
            return {**value, "execution_order": "single"}
        if source_mode == "undetermined":
            return {**value, "execution_order": "undetermined"}
        return value

    @model_validator(mode="after")
    def validate_plan(self) -> "RequestAnalysis":
        """拒绝前后矛盾的计划；不会因此证明模型理解正确。"""
        if (self.source_mode == "skill") != (self.skill_id is not None):
            raise ValueError("技能来源与技能编号不一致。")
        valid = {"skill": {"single"}, "file": {"single"}, "web": {"single"}, "existing": {"single"}, "both": {"parallel", "file_then_web"},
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
