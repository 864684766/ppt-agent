"""read_skill的模型输入与公开输出；不包含脚本执行参数或本机绝对路径。"""

from typing import TypedDict

from pydantic import BaseModel, ConfigDict, Field, field_validator

from validators.skills.resource_path_validator import validate_resource_path


class ReadSkillInput(BaseModel):
    """模型使用发现结果中的编号，省略相对路径时读取入口。"""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    skill_id: str = Field(min_length=1, pattern=r"^[^/\\:.\s][^/\\:]*$", description=(
        "必填，从list_skills结果原样选择skill_id，例如fitness-nutrition；"
        "它是技能目录编号，可能与name不同。不能传绝对路径、斜杠、反斜杠、冒号或以点开头的路径。"
    ))
    resource_path: str = Field(
        default="SKILL.md", min_length=1, max_length=240,
        description="省略时读取 SKILL.md。附属文件填写技能说明明确引用的相对路径，限 references 或 templates 的 .md、.txt 及 scripts 的 .py、.js、.mjs、.ts、.ps1、.sh 源码，例如 references/search-flight.md。",
    )

    # 工具输入与独立磁盘调用共用同一套相对路径规则。
    check_path = field_validator("resource_path")(validate_resource_path)


class ReadSkillOutput(TypedDict):
    """正文原样交给模型理解；TypedDict只定义结果形状，不自动校验。"""

    # 本次读取的目录编号，对应输入及list_skills返回的skill_id。
    skill_id: str
    # 技能内相对文件标识，默认 SKILL.md；不是本机绝对路径。
    resource_path: str
    # 去掉 BOM 的 UTF-8 正文，入口包含 YAML 头部，附属文本最多 64 KiB。
    content: str
