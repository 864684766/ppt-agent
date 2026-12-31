"""宿主解析的访问范围和待审核操作，不接受模型自行授予权限。"""

from dataclasses import dataclass

from models.skills.skill_decision import SkillNextAction, SkillToolCall


@dataclass(frozen=True)
class SkillAccess:
    """一次已知的外部访问，或尚未解析实际访问的调用提议。"""

    operation: str  # 访问解析器返回的操作名，必须存在于当前启用清单。
    target: str  # 规范化路径、服务主机及端口或调用名称，不含查询参数。
    purpose: str  # 运行时提供的用途说明，不使用模型生成的审批文案。


@dataclass(frozen=True)
class PendingSkillReview:
    """本次待审核的提议副本，不能直接作为执行许可。"""

    skill_id: str  # 已选技能编号，仅用于隔离审批范围，不参与能力匹配。
    action: SkillNextAction | SkillToolCall  # 已校验的操作及参数，仅在进程内保留。
    accesses: tuple[SkillAccess, ...]  # 暂停时的访问项，恢复时重新核对。
    approved: frozenset[str] = frozenset()  # 仅当前操作已逐项确认的范围。
