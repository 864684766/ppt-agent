"""本机依赖安装。由此处核对安装来源、生成待审请求、执行并验证，目标命令另行审批。"""

from pathlib import Path
import re

from diagnostics.operation_logging import log_operation
from domain.skills.skill_command import SkillCommandError
from integrations.skills import local_process
from models.skills.skill_decision import CommandStage, SkillNextAction, SkillToolCall

# 匹配受支持的安装器语法，不按具体技能或包名分派。禁止本地路径、URL 和附加命令。
_INSTALL = re.compile(r"(?:npm (?:i|install) (?:-g|--global) (?:@[\w.-]+/)?[a-z0-9][\w.-]*(?:@[\w.-]+)?"
                      r"|uv tool install [a-zA-Z0-9][\w.-]*(?:==[\w.-]+)?)", re.ASCII)


def is_install_request(action: SkillNextAction) -> bool:
    """识别直接提交的安装操作，要求改走来源校验与独立审批。"""
    return Path(action.target).stem.lower() in {"npm", "uv"} and action.arguments[:1] in (["install"], ["i"], ["tool"])


def prepare_install(call: SkillToolCall, action: SkillNextAction, docs: tuple[str, ...],
                    network: str) -> CommandStage | str:
    """用原调用、已读说明和网络权限名构造安装阶段。无可靠方法时只反馈给 Agent。"""
    install = action.install_command
    if not install:
        return f"本机找不到 {call.target}。请根据已读技能查找安装方法，未提供时询问用户，禁止猜测。"
    # 如果模型根据缺失结果补交了安装方式，保留之前已核验的原任务条件。
    previous = next((item for item in reversed(call.activation.results)
                     if item.failed and item.arguments.get("target") == call.target), None)
    if previous and {**previous.arguments, "install_command": install} != call.arguments:
        raise SkillCommandError("补充安装指令时原任务参数发生变化，请重新确认任务。")
    if not _INSTALL.fullmatch(install) or not any(
            re.search(r"(?m)(?:^\s*|\x60)" + re.escape(install) + r"(?=\x60|\s*$)", doc) for doc in docs):
        return "无法核实安装指令或当前安装方式不受支持。请询问用户如何继续，不要改用其他命令绕过。"
    installer, *argv = install.split()
    program = local_process.find_program(installer)
    if not program:
        return f"本机缺少安装程序 {installer}，请询问用户如何继续。"
    if len(program) > 1024 or not program.isprintable():
        raise SkillCommandError("安装程序路径无效，已停止。")
    if installer == "npm":
        # 禁止安装包生命周期脚本，安装后另行验证目标命令。
        argv.append("--ignore-scripts")
    return CommandStage(program, tuple(argv), True, network)


@log_operation("skills.local_install")
async def install_and_verify(stage: CommandStage, target: str) -> str:
    """仅执行已审核的安装请求，不传查询密钥。退出异常或 PATH 仍无目标时停止。"""
    code, _, _ = await local_process.run_process(stage, {})
    program = local_process.find_program(target)
    if code or not program:
        raise SkillCommandError(f"安装失败或 PATH 中仍找不到 {target}，未执行原任务。")
    return program
