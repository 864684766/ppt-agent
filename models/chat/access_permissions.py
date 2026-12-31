"""单次聊天请求携带的访问权限快照。"""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field


class AccessPermissions(BaseModel):
    """来源于当前客户端；未提交时默认逐项询问，不代表已认证的用户权限。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    full_access: bool = Field(default=False, description="本次请求是否自动允许网页检索及技能调用、联网、外部文件读、新建、修改、删除审核，默认false。")
    scopes: list[Annotated[str, Field(min_length=1, max_length=1024)]] = Field(
        default_factory=list, max_length=100,
        description="当前浏览器记住的工具标识 tool:工具名 或普通网页研究范围，最多100项；为空时逐项询问。",
    )
