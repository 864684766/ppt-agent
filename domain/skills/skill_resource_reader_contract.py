"""技能附属资源读取的领域协议。"""

from typing import Protocol


class SkillResourceReadError(RuntimeError):
    """资源不存在、路径越界或文本不可读时使用的安全错误。"""


class SkillResourceReader(Protocol):
    """按技能编号和相对资源路径读取一个文本资源。"""

    def read(self, *, skill_id: str, resource_path: str) -> str:
        """返回资源正文，失败时抛出SkillResourceReadError。"""

