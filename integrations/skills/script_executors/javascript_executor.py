"""使用部署环境中的 Node.js 运行技能脚本。"""

from domain.skills.skill_command import SkillCommandError
from integrations.skills import local_process
from models.skills.skill_decision import CommandStage

# 这些运行时名称不能作为普通 CLI 绕过脚本源码审核。
PROGRAM_NAMES = {"node", "nodejs"}


def prepare_script(target: str, arguments: list[str], script_root: str, network: str) -> CommandStage:
    """将已读相对路径、任务参数、核验目录和联网操作名组装为待审核快照。

    从服务 PATH 查找 Node.js，缺失时停止审批。此处不启动进程。
    """
    program = local_process.find_program("node")
    if not program:
        raise SkillCommandError("未找到 Node.js，请确认服务运行环境已安装 Node.js 且 PATH 中可以找到 node。")
    # Node.js 直接接收脚本和参数，沿用公共基础环境，无需专属变量。
    return CommandStage(program, (target, *arguments), False, network, script_root)
