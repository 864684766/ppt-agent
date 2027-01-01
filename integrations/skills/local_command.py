"""本机 CLI 适配器。只在用户授权后启动进程，不具备文件或网络隔离能力。"""

from pathlib import Path
import re

from diagnostics.operation_logging import log_operation
from domain.skills.skill_command import ScriptEnvironment, SkillCommandError
from domain.skills.skill_reader_contract import SkillReadError
from integrations.skills import local_install, local_process
from integrations.skills.local_skill_reader import LocalSkillReader
from integrations.skills.local_script_environment import LocalScriptEnvironment
from models.skills.skill_decision import CommandStage, SkillNextAction, SkillToolCall

_AUTH = "技能服务认证失败。请根据技能和服务商的说明检查认证配置，请勿在聊天中发送密钥。"


class LocalCommandRunner:
    """本机工具探测、经授权的依赖安装与命令执行。技能只提供说明和参数。"""

    def __init__(self, network_operation: str, skills_root: Path | None = None,
                 script_environment: ScriptEnvironment | None = None):
        """network_operation 来自联网操作，skills_root 与读取器使用同一目录，脚本环境默认使用本机实现。"""
        self._network = network_operation
        self._skills_root = skills_root
        self._scripts = script_environment or LocalScriptEnvironment()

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
    async def prepare(self, call: SkillToolCall) -> CommandStage | str | None:
        """核对请求，返回待审核阶段或模型反馈。未接入的脚本返回 None，无法安全执行时抛出异常。"""
        action = SkillNextAction.model_validate(call.arguments)
        docs = (call.activation.entry["content"], *call.activation.references.values())
        if not self._network or call.activation.task.get("allow_web") is False:
            raise SkillCommandError("当前禁止联网，本机无法隔离命令的网络访问，已停止。")
        if call.target.startswith("scripts/"):
            # 环境负责决定需要安装还是可以运行。两者都先交给原审批流程。
            stage = self._scripts.prepare(call, self._script_root(call), self._network)
            return self._checked_stage(stage) if stage else None
        # 已注册的解释器必须通过脚本入口使用，不能用普通命令跳过源码核验。
        program_name = Path(call.target).stem.lower()
        if self._scripts.is_runtime(program_name):
            return "运行技能脚本请先读取源码，再提交脚本类操作，target 填 scripts/ 下的相对路径。"
        if not re.fullmatch(r"[a-zA-Z0-9][\w.-]{0,79}", call.target) or not any(
                re.search(r"(?<![\w.-])" + re.escape(call.target) + r"(?![\w.-])", doc) for doc in docs):
            raise SkillCommandError("请核对技能说明中的程序名。")
        # 安装程序不能被当成普通目标绕过安装来源校验。
        if local_install.is_install_request(action):
            return "请提交原任务的目标命令，依赖安装只能使用 install_command 字段。"
        program = local_process.find_program(call.target)
        if program:
            return self._checked_stage(CommandStage(program, tuple(action.arguments), False, self._network))
        return local_install.prepare_install(call, action, docs, self._network)

    @staticmethod
    def _checked_stage(stage: CommandStage) -> CommandStage:
        """检查待审核快照并原样返回。参数过长、不可展示或存在批处理展开风险时拒绝。"""
        program, argv = stage.program, stage.argv
        if (len(program) + sum(len(arg) + 3 for arg in argv) > 1400
                or any(not arg.isprintable() for arg in argv)
                or (program.lower().endswith((".cmd", ".bat")) and
                    any(re.search(r'[&|<>^%!"()]', arg) for arg in argv))):
            raise SkillCommandError("本机命令参数无法安全展示或执行，请核对参数。")
        return stage

    @log_operation("skills.command_execute")
    async def execute(self, call: SkillToolCall) -> CommandStage | str:
        """安装后验证命令，执行失败返回安全提示，成功时返回工具输出。"""
        stage = call.command
        action = SkillNextAction.model_validate(call.arguments)
        # 授权等待期间脚本可能被替换，不能沿用旧审批执行变更后的文件。
        if stage.script_root and await self.prepare(call) != stage:
            raise SkillCommandError("技能目录、依赖或运行环境已变化，请重新发起任务。")
        try:
            if stage.script_root:
                # 环境负责安装、验证和运行。下一阶段仍需独立审核。
                outcome = await self._scripts.execute(call)
                if isinstance(outcome, CommandStage):
                    return self._checked_stage(outcome)
                code, output, auth_failed = outcome
            elif stage.install:
                program = await local_install.install_and_verify(stage, call.target)
                return self._checked_stage(CommandStage(program, tuple(action.arguments), False, self._network))
            else:
                code, output, auth_failed = await local_process.run_process(stage)
        except TimeoutError:
            raise SkillCommandError("本机命令超时，请先核实操作状态，避免重复执行。") from None
        except (OSError, NotImplementedError):
            raise SkillCommandError("无法运行本机程序，请检查运行环境与程序路径。") from None
        if auth_failed:
            raise SkillCommandError(_AUTH)
        # 退出失败与正常退出但没有标准输出是不同结果，不推断参数有误。
        if code:
            raise SkillCommandError(f"程序执行失败（退出码 {code}），未获得可用结果。")
        if not output:
            raise SkillCommandError("程序正常退出，但没有返回标准输出。")
        return output
