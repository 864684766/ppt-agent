"""技能附属文本资源的工具输入与输出契约。"""

from typing import TypedDict

from pydantic import BaseModel, ConfigDict, Field, field_validator

from validators.skills.resource_path_validator import validate_resource_path


class ReadSkillResourceInput(BaseModel):
    """模型请求读取某个技能的一个相对文本资源。"""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    skill_id: str = Field(
        min_length=1,
        pattern=r"^[^/\\:.\s][^/\\:]*$",
        description="必填，必须是list_skills返回的技能目录编号，不能填写路径。",
    )
    resource_path: str = Field(
        min_length=1,
        max_length=240,
        description=(
            "必填，技能目录内的相对文本路径，例如references/FORMULAS.md或templates/STYLE.md。"
            "不能以斜杠开头，不能包含..，只允许.md或.txt文件。"
        ),
    )

    # 同一套路径约束在模型边界和独立磁盘调用时都生效。
    check_path = field_validator("resource_path")(validate_resource_path)


class ReadSkillResourceOutput(TypedDict):
    """公开给模型的资源读取结果，不暴露本机绝对路径。"""

    skill_id: str  # 已选技能的目录编号。
    resource_path: str  # 此次读取的技能内相对路径。
    content: str  # 去掉 BOM 的 UTF-8 文本，单文件最多 64 KiB。

