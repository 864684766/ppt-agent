"""本机 CLI 适配器。只在用户授权后启动进程，不具备文件或网络隔离能力。"""

from collections.abc import Mapping
from pathlib import Path
import re
import sys

from pydantic import SecretStr

from diagnostics.operation_logging import log_operation
from domain.skills.skill_command import SkillCommandError
from domain.skills.skill_reader_contract import SkillReadError
from integrations.skills import local_install, local_process
from integrations.skills.local_skill_reader import LocalSkillReader
from models.skills.skill_decision import CommandStage, SkillNextAction, SkillToolCall

_AUTH = "技能服务认证失败。请检查服务端 SKILL_CLI_KEYS 中的密钥及权限，重启后重试。请勿在聊天中发送密钥。"


class LocalCommandRunner:
    """本机工具探测、经授权的依赖安装与命令执行。技能只提供说明和参数。"""

    def __init__(self, keys: Mapping[str, SecretStr], network_operation: str, skills_root: Path | None = None):
        """keys 是按技能和程序隔离的凭据，network_operation 来自联网操作，skills_root 与读取器使用同一目录。"""
        self._keys = keys
        self._network = network_operation
        self._skills_root = skills_root

    def _credentials(self, call: SkillToolCall, action: SkillNextAction) -> dict[str, str]:
        """只按当前技能、命令及变量名取值。缺少必填密钥时只公开配置名称。"""
        if not action.key_env and not action.key_required:
            return {}
        if not action.key_env:
            raise SkillCommandError("技能需要密钥，但缺少认证变量名称。请检查技能配置说明，勿在聊天中发送密钥。")
        name = f"{call.activation.entry['skill_id']}/{call.target}/{action.key_env}"
        value = self._keys.get(name)
        secret = value.get_secret_value().strip() if value else ""
        if not secret and action.key_required:
            raise SkillCommandError(f"缺少必填密钥 {action.key_env}。请在服务端 .env 的 SKILL_CLI_KEYS 中配置 "
                                    f"{name}，重启后重试。请勿在聊天中发送密钥。")
        return {action.key_env: secret} if secret else {}

    def _script_root(self, call: SkillToolCall) -> str:
        """复用读取器的路径、链接和文件校验，确认磁盘脚本仍与本轮已读源码相同。"""
        skill_id = call.activation.entry["skill_id"]
        if self._skills_root is None or call.target not in call.activation.references:
            raise SkillCommandError("请先读取当前技能的脚本。")
        try:
            current = LocalSkillReader(directory=self._skills_root).read(skill_id=skill_id, resource_path=call.target)
        except SkillReadError:
            raise SkillCommandError("技能脚本无法读取，请检查路径。") from None
        if current != call.activation.references[call.target]:
            raise SkillCommandError("技能脚本内容已变化，请重新发起任务。")
        return str((self._skills_root / skill_id).resolve())

    @log_operation("skills.command_probe")
    async def prepare(self, call: SkillToolCall) -> CommandStage | str:
        """核对已读说明与原命令，缺失时向模型报告。只有文档中明确的安装指令才可提交审批。"""
        action = SkillNextAction.model_validate(call.arguments)
        docs = (call.activation.entry["content"], *call.activation.references.values())
        if not self._network or call.activation.task.get("allow_web") is False:
            raise SkillCommandError("当前禁止联网，本机无法隔离命令的网络访问，已停止。")
        if call.target.startswith("scripts/") and call.target.endswith(".py"):
            # Python 脚本使用与后端相同的解释器，不从 PATH 选择 WindowsApps 别名。
            if not sys.executable:
                raise SkillCommandError("当前服务无法确定 Python 解释器，请检查部署环境。")
            root = self._script_root(call)
            return self._stage(sys.executable, [call.target, *action.arguments], root)
        if Path(call.target).stem.lower() in {"python", "python3", "py"}:
            return "运行技能 Python 文件请先读取源码，再提交脚本类操作，target 填 scripts/ 下的相对路径。"
        if not re.fullmatch(r"[a-zA-Z0-9][\w.-]{0,79}", call.target) or not any(
                re.search(r"(?<![\w.-])" + re.escape(call.target) + r"(?![\w.-])", doc) for doc in docs):
            raise SkillCommandError("请核对技能说明中的程序名。")
        if action.key_env and not any(action.key_env in doc for doc in docs):
            raise SkillCommandError("技能说明中未找到指定的认证变量，请核对配置。")
        # 安装程序不能被当成普通目标绕过安装来源校验。
        if local_install.is_install_request(action):
            return "请提交原任务的目标命令，依赖安装只能使用 install_command 字段。"
        self._credentials(call, action)
        program = local_process.find_program(call.target)
        if program:
            return self._stage(program, action.arguments)
        return local_install.prepare_install(call, action, docs, self._network)

    def _stage(self, program: str, argv: list[str], script_root: str = "") -> CommandStage:
        """生成审核快照。Windows 批处理可能由系统解释，拒绝控制符和命令展开字符。"""
        if (len(program) + sum(len(arg) + 3 for arg in argv) > 1400
                or any(not arg.isprintable() for arg in argv)
                or (program.lower().endswith((".cmd", ".bat")) and
                    any(re.search(r'[&|<>^%!"()]', arg) for arg in argv))):
            raise SkillCommandError("本机命令参数无法安全展示或执行，请核对参数。")
        return CommandStage(program, tuple(argv), False, self._network, script_root)

    @log_operation("skills.command_execute")
    async def execute(self, call: SkillToolCall) -> CommandStage | str:
        """安装成功必须重新查到命令并返回待审阶段。查询失败不传异常正文，成功仅返回脱敏输出。"""
        stage = call.command
        action = SkillNextAction.model_validate(call.arguments)
        # 授权等待期间脚本可能被替换，不能沿用旧审批执行变更后的文件。
        if stage.script_root and self._script_root(call) != stage.script_root:
            raise SkillCommandError("技能目录已变化，请重新发起任务。")
        try:
            if stage.install:
                program = await local_install.install_and_verify(stage, call.target)
                return self._stage(program, action.arguments)
            credentials = self._credentials(call, action)
            code, output, auth_failed = await local_process.run_process(stage, credentials)
        except TimeoutError:
            raise SkillCommandError("本机命令超时，请先核实操作状态，避免重复执行。") from None
        except (OSError, NotImplementedError):
            raise SkillCommandError("无法运行本机程序，请检查运行环境与程序路径。") from None
        if auth_failed:
            raise SkillCommandError(_AUTH)
        if code or not output:
            raise SkillCommandError("命令失败或未返回结果，请检查参数和服务配置。")
        for secret in credentials.values():
            output = output.replace(secret, "[已隐藏]")
        return output
