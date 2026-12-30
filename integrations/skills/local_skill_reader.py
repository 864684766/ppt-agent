"""从宿主绑定的本地技能目录读取入口或附属文本。"""

import logging
from pathlib import Path

from validators.skills.resource_path_validator import validate_resource_path

from integrations.skills.skill_header_reader import read_skill_header
from integrations.skills.skill_metadata_parser import parse_skill_metadata
from diagnostics.operation_logging import log_operation
from domain.skills.skill_reader_contract import SkillReadError


logger = logging.getLogger(__name__)


class LocalSkillReader:
    """只读取技能目录内登记范围中的文本文件，不执行文件内容。"""

    def __init__(self, *, directory: Path) -> None:
        """保存技能根目录；真正读取发生在read调用时。"""
        self._directory = directory.resolve()

    @log_operation("skills.LocalSkillReader.read")
    def read(self, *, skill_id: str, resource_path: str = "SKILL.md") -> str:
        """读取一个技能内的相对文本资源。

        skill_id来自技能发现结果，resource_path 默认为入口，附属路径由技能说明给出，读取失败抛出 SkillReadError。
        绝对路径、父目录跳转、链接文件和非文本后缀都会拒绝，避免模型借此访问技能目录外的文件。
        """
        try:
            skill_folder = self._validate_skill_id(skill_id)
            # 复用发现工具的头部规则，普通目录不能伪装成已登记技能。
            entry = skill_folder / "SKILL.md"
            self._validate_no_symlink(entry, skill_folder)
            parse_skill_metadata(read_skill_header(entry), skill_id=skill_id)
            validate_resource_path(resource_path)
            # 入口保持完整，附属文件单独限长，避免参考资料挤占上下文。
            if resource_path == "SKILL.md":
                content = entry.read_text(encoding="utf-8-sig")
            else:
                content = self._read_resource(skill_folder, resource_path)
            logger.info("event=skill_read_result content_chars=%s", len(content))
            return content
        except (OSError, UnicodeError):
            reason = "技能资源不存在、不可读或不是UTF-8文本。"
        except ValueError as error:
            reason = str(error)
        logger.warning("未读取技能文本：%s", reason)
        raise SkillReadError(f"无法读取技能资源：{reason}") from None

    def _read_resource(self, skill_folder: Path, resource_path: str) -> str:
        """从已校验的技能目录按相对路径读取 UTF-8 文本，链接、非文件和超限内容拒绝读取。"""
        path = skill_folder / resource_path
        self._validate_no_symlink(path, skill_folder)
        if not path.is_file():
            raise ValueError("技能资源不存在或不是文件。")
        # 多读一个字节即可区分刚好达到上限与超限，不返回截断的正文。
        limit = 64 * 1024
        with path.open("rb") as resource:
            raw = resource.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("资源超过 64 KiB。")
        return raw.decode("utf-8-sig")

    def _validate_skill_id(self, skill_id: str) -> Path:
        """只接受一级技能目录编号，并确认目录位于宿主绑定根目录内。"""
        if not skill_id or skill_id.endswith((" ", ".")) or skill_id.startswith(".") or any(char in skill_id for char in "/\\:"):
            raise ValueError("技能编号无效，请使用list_skills返回的skill_id。")
        folder = self._directory / skill_id
        if not folder.is_dir() or folder.is_symlink() or folder.is_junction():
            raise ValueError("技能目录不存在或不允许读取链接目录。")
        if not folder.resolve().is_relative_to(self._directory):
            raise ValueError("技能目录不在约定目录内。")
        return folder

    @staticmethod
    def _validate_no_symlink(path: Path, skill_folder: Path) -> None:
        """检查资源文件及其父目录，防止符号链接把读取带出技能目录。"""
        if not path.is_relative_to(skill_folder):
            raise ValueError("路径越界。")
        current = path
        while current != skill_folder:
            if current.is_symlink() or current.is_junction():
                raise ValueError("不读取通过链接指向的技能资源。")
            current = current.parent
        if not path.resolve().is_relative_to(skill_folder.resolve()):
            raise ValueError("技能资源不在约定目录内。")
