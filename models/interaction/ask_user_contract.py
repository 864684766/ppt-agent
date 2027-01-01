"""技能模型提交普通追问，工作流分配问题编号并等待用户回答。"""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator

from validators.interaction.user_question_validator import MAX_OPTION_CHARS, MAX_OPTIONS, MAX_QUESTION_CHARS, MAX_REASON_CHARS


class AskUserInput(BaseModel):
    """技能要求先询问用户或确认事实时，单独提出一个问题并暂停。不得索要密钥、凭据或操作授权。"""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    question: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS,
                          description="面向用户的单个明确问题。只询问当前步骤必需且用户尚未明确的信息。")
    reason: str = Field(min_length=1, max_length=MAX_REASON_CHARS,
                        description="向用户简短说明为什么需要这个回答，不能包含内部推理或敏感信息。")
    options: list[Annotated[str, Field(min_length=1, max_length=MAX_OPTION_CHARS)]] = Field(
        default_factory=list, max_length=MAX_OPTIONS,
        description="按技能说明列出当前问题的互异选项。开放问题省略或给空数组，用户始终可自由输入。")

    @field_validator("options")
    @classmethod
    def unique_options(cls, options: list[str]) -> list[str]:
        """按模型顺序保留每个已去空白的选项一次，避免追问转入对话计划时被拒绝。"""
        return list(dict.fromkeys(options))
