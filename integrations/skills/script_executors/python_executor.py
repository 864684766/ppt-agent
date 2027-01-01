"""使用后端所在的 Python 环境运行技能脚本。"""

import sys

from domain.skills.skill_command import SkillCommandError
from models.skills.skill_decision import CommandStage

# 这些运行时名称不能作为普通 CLI 绕过脚本源码审核。
PROGRAM_NAMES = {"python", "python3", "py"}


def prepare_script(target: str, arguments: list[str], script_root: str, network: str) -> CommandStage:
    """将已读相对路径、任务参数、核验目录和联网操作名组装为待审核快照。

    使用后端解释器，无法定位时停止审批。此处不启动进程。
    """
    if not sys.executable:
        raise SkillCommandError("当前服务无法确定 Python 解释器，请检查部署环境。")
    # Windows 管道使用 UTF-8，避免在技能目录写入字节码。
    environment = (("PYTHONIOENCODING", "utf-8"), ("PYTHONDONTWRITEBYTECODE", "1"))
    return CommandStage(sys.executable, (target, *arguments), False, network, script_root, environment)
