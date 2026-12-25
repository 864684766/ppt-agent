"""技能规划只描述意图。授权、技能编号和执行文件均由宿主控制。"""

from typing import TypedDict

from pydantic import BaseModel, ConfigDict, Field


class SkillCall(BaseModel):
    """单个脚本操作。参数始终作为独立字符串传递，不接受命令行。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    operation: str = Field(pattern="^[a-z0-9_]{1,40}$", description="宿主提供的操作编号，例如 bmi。")
    arguments: list[str] = Field(min_length=1, max_length=8, description="按操作签名排列的参数字符串，单位按签名换算。")


class SkillPlan(BaseModel):
    """模型可以选择零项或多项操作，默认只使用入口说明。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    resources: list[str] = Field(default_factory=list, max_length=3, description="本轮需读的参考文本相对路径，最多三个。")
    calls: list[SkillCall] = Field(default_factory=list, max_length=5, description="按顺序申请的已登记操作，最多五项。")
    save_report: bool = Field(False, description="用户明确要求保存计算结果时申请新建文本报告。")


class SkillSession(TypedDict):
    """仅在当前任务的内存检查点中保存，恢复时不让模型重新决定参数。"""

    instructions: str  # 入口说明及已获准读入的参考资料。
    pending: dict  # 剩余的 SkillPlan，按资源、计算、保存的顺序消费。
    outputs: list[str]  # 当前任务已完成的脚本输出，供大纲及可选报告使用。
    scope: str  # 当前卡片绑定的操作范围，空串表示暂无申请。
    once: bool  # 用户批准一次后为真，处理当前操作后立即清除。
