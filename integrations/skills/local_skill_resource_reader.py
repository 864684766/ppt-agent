"""从宿主绑定的本地技能目录按需读取附属文本资源。"""

import logging
from pathlib import Path

from validators.skills.resource_path_validator import validate_resource_path

from integrations.skills.skill_header_reader import read_skill_header
from integrations.skills.skill_metadata_parser import parse_skill_metadata
from diagnostics.operation_logging import log_operation
from domain.skills.skill_resource_reader_contract import SkillResourceReadError


logger = logging.getLogger(__name__)


class LocalSkillResourceReader:
    """只读取技能目录内登记范围中的文本文件，不执行文件内容。"""

    def __init__(self, *, directory: Path) -> None:
        """保存技能根目录；真正读取发生在read调用时。"""
        self._directory = directory.resolve()

    @log_operation("skills.LocalSkillResourceReader.read")
    def read(self, *, skill_id: str, resource_path: str) -> str:
        """读取一个技能内的相对文本资源。

        skill_id来自技能发现结果，resource_path由技能说明中的相对路径给出。
        绝对路径、父目录跳转、链接文件和非文本后缀都会拒绝，避免模型借此访问技能目录外的文件。
        """
        try:
            skill_folder = self._validate_skill_id(skill_id)
            # 复用发现工具的头部规则，普通目录不能伪装成已登记技能。
            entry = skill_folder / "SKILL.md"
            self._validate_no_symlink(entry, skill_folder)
            parse_skill_metadata(read_skill_header(entry), skill_id=skill_id)
            validate_resource_path(resource_path)
            path = skill_folder.joinpath(*resource_path.split("/"))
            self._validate_no_symlink(path, skill_folder)
            if not path.is_file():
                raise ValueError("技能资源不存在或不是文件。")
            with path.open("rb") as resource:
                raw = resource.read(65537)
            if len(raw) > 65536:
                raise ValueError("资源超过 64 KiB。")
            content = raw.decode("utf-8-sig")
            logger.info("event=skill_resource_read_result content_chars=%s", len(content))
            return content
        except (OSError, UnicodeError):
            reason = "技能资源不存在、不可读或不是UTF-8文本。"
        except ValueError as error:
            reason = str(error)
        logger.warning("未读取技能附属资源：%s", reason)
        raise SkillResourceReadError(f"无法读取技能资源：{reason}") from None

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

