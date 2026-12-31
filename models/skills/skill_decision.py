"""技能阶段的内部交接数据和模型决策，不是可直接执行的命令。"""

from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, create_model, model_validator

from models.skills.read_skill_contract import ReadSkillOutput


class SkillOperation(BaseModel):
    """宿主启用的一种操作。名称可配置，审核方式必须有对应实现。"""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,47}$", description="模型使用的唯一操作名，不能为 finish。")
    kind: Literal["file", "network", "command", "script", "mcp", "search"] = Field(
        description="search 为宿主提供的真实网页搜索，其余类型仅审核文件、网络接口、命令、脚本或 MCP 提议。")
    label: str = Field(min_length=1, max_length=48, description="模型和用户看到的操作名称，不授予权限。")


@dataclass(frozen=True)
class SkillToolResult:
    """已完成的一次工具交互，供技能模型继续决策，不进入 HTTP 响应或图检查点。"""

    call_id: str  # 原始调用编号，用于配对工具消息。
    operation: str  # 实际绑定的工具名。
    arguments: dict[str, object]  # 通过工具输入契约校验的参数。
    content: str  # 工具公开输出的 JSON 或安全错误说明。
    failed: bool  # 失败时不把空结果视为成功。


@dataclass(frozen=True)
class SkillActivation:
    """主 Agent 交给 SkillAgent 的本轮快照，用于决策、追问与授权后继续执行。"""

    # 不含技能目录的原始任务，包括消息、来源限制、日期和历史摘录。
    task: dict[str, object]
    # 已核对目录、实际读取的 SKILL.md，正文不进入检查点和 HTTP 响应。
    entry: ReadSkillOutput
    # 本次决策已读附属文件，追问时由工作流短暂保留，恢复前复制。
    references: dict[str, str] = field(default_factory=dict)
    # 仅包含用户输入，排除助手提问和参考资料，供条件原文核对。
    user_inputs: tuple[str, ...] = ()
    # 续答或工具执行后复用结果，防止重新搜索或丢失来源。
    results: tuple[SkillToolResult, ...] = ()
    # 在同一轮的工具调用之间累计模型调用次数，不能通过执行工具重置预算。
    model_calls: int = 0


@dataclass(frozen=True)
class SkillToolCall:
    """宿主已绑定的真实工具请求。审核时保存原参数和技能现场，不能由模型指定端点。"""

    operation: str  # 已绑定的工具名称。
    target: str  # 服务端注入的固定目标。
    arguments: dict[str, object]  # 工具输入模型校验后的参数。
    call_id: str  # 模型请求编号。
    activation: SkillActivation  # 仅在进程内保留的原始任务和已读资源。


class SkillParameter(BaseModel):
    """一个用户条件。必填项逐项列出，即使未知也要保留；未提供的选填项省略。"""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    label: str = Field(min_length=1, max_length=80, description="用户能理解的中文参数名称，不含参数值。")
    required: bool = Field(description="按已读技能对当前操作的说明判断，必填为 true，选填为 false。")
    quote: str = Field(default="", description="支持此条件的连续用户原话，来自 user_inputs。必填值未知时留空。")
    tokens: list[str] = Field(default_factory=list, max_length=64, description=(
        "按当前已读技能对该操作的调用说明，将该条件的非敏感参数按传入顺序写成字符串数组。保留说明规定的参数边界，不自行添加参数名或分隔符。必填值未知时返回空数组。"))


class SkillNextAction(BaseModel):
    """提交一项外部操作提议，或用 finish 返回可直接交付的答案。不会自行执行或授权。"""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    operation: str = Field(min_length=1, description="使用当前启用的操作名或 finish。")
    answer: str = Field(default="", description=(
        "仅 finish 时必填，按已读技能和用户要求写出可交付的完整正文。不得虚构外部结果，其他操作省略。"))
    target: str = Field(default="", max_length=1024, description=(
        "只填已读脚本相对路径、程序名、HTTP(S) 接口地址（不含凭据、查询串或片段）、MCP 工具名或本地绝对文件路径。禁止填写密钥及敏感查询参数。finish 时省略。"))
    subcommand: str = Field(default="", pattern=r"^[\w.-]*$", max_length=128,
                            description="仅命令类操作且已读技能明确要求固定子命令时填写，其他情况省略。不得包含查询条件。")
    parameters: list[SkillParameter] = Field(default_factory=list, max_length=64, description=(
        "按顺序列出全部必填参数和用户明确指定的选填参数。缺少必填值也要列出该项。禁止密钥、认证头。finish 时省略。"))

    @property
    def arguments(self) -> list[str]:
        """供本地调试查看按顺序展开的参数，不作为模型输入字段。"""
        prefix = [self.subcommand] if self.subcommand else []
        return prefix + [token for parameter in self.parameters for token in parameter.tokens]

    @model_validator(mode="after")
    def validate_action(self) -> "SkillNextAction":
        """结束必须有实际正文；待审核的操作不能提前附带结果。"""
        if self.operation == "finish":
            if not self.answer:
                raise ValueError("结束决策必须提供可交付的答案。")
            if self.target or self.parameters or self.subcommand:
                raise ValueError("结束决策不能携带目标或参数。")
        elif self.answer:
            raise ValueError("外部操作提议不能同时提交答案。")
        elif not self.target:
            raise ValueError("操作提议缺少目标。")
        return self


def build_action_model(operations: tuple[SkillOperation, ...]) -> type[SkillNextAction]:
    """按启动时的清单生成工具模型，模型看到的枚举与实际校验使用同一个类型。"""
    names = tuple(item.name for item in operations) + ("finish",)
    descriptions = [f"{item.name} 为{item.label}（{item.kind}）" for item in operations]
    descriptions.append("finish 表示无需外部操作且已在 answer 提供完整答案")
    # create_model 继承公共字段及校验，仅将 operation 收窄为本次启用的名称。
    return create_model("SkillNextAction", __base__=SkillNextAction,
                        operation=(Literal[names], Field(description="。".join(descriptions))))
