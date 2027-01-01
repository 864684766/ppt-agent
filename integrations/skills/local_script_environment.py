"""技能脚本的本机依赖环境。准备阶段只读，安装和脚本运行分别由宿主授权。"""

from dataclasses import replace
from io import BytesIO
import json
from pathlib import Path
import re
import sys
from uuid import NAMESPACE_URL, uuid5

import yaml

from diagnostics.operation_logging import log_operation
from domain.skills.skill_command import SkillCommandError
from integrations.skills import local_process
from integrations.skills.skill_header_reader import read_skill_header
from integrations.skills.script_executors import javascript_executor, python_executor
from models.skills.skill_decision import CommandStage, SkillNextAction, SkillToolCall

# 安装选项由宿主固定。虚拟环境只使用二进制包，npm 不运行生命周期脚本。
_UV_INSTALL = ("pip", "install", "--no-config", "--only-binary", ":all:", "--python")
_NPM_INSTALL = ("install", "--prefix", ".", "--ignore-scripts", "--no-save", "--package-lock=false")
_EXECUTORS = {".py": python_executor, ".js": javascript_executor}
# 只接受普通仓库包名和版本，不把技能文本作为 shell 命令、URL 或安装器选项执行。
_PY_PACKAGE = re.compile(r"[A-Za-z0-9][\w.-]*(?:\[[\w,.-]+\])?(?:(?:==|>=|<=|~=|!=|>|<)[\w.*+-]+(?:,(?:==|>=|<=|~=|!=|>|<)[\w.*+-]+)*)?", re.ASCII)
_JS_PACKAGE = re.compile(r"(?P<name>(?:@[\w.-]+/)?[a-z0-9][\w.-]*)(?:@[\w.^~-]+)?", re.ASCII)


def _local_path(root: Path, name: str) -> Path:
    """定位固定的环境或声明文件，拒绝重定向至其他位置的链接。"""
    path = root / name
    if path.is_symlink() or path.is_junction() or path.resolve() != path:
        raise SkillCommandError("技能依赖文件或目录不能使用链接。")
    return path


def _environment_folder(root: Path, python: bool) -> Path:
    """按已核验的技能绝对目录定位依赖。Python 环境放在源码监听范围外，避免热重载中断安装。"""
    if not python:
        # Node.js 按脚本所在目录向上解析本地依赖。
        return _local_path(root, "node_modules")
    # 同名技能在不同项目中不可共用环境。仅计算路径，批准前不创建目录。
    cache = Path.home().resolve() / ".ppt-agent" / "environments"
    return _local_path(cache, uuid5(NAMESPACE_URL, root.as_uri()).hex)


async def _run_installer(stage: CommandStage, failure: str) -> None:
    """执行已批准的创建或安装阶段，区分 Windows 控制台中断和安装器自身失败。"""
    code, _, _ = await local_process.run_process(stage)
    if code == 0xC000013A:
        raise SkillCommandError("安装进程被中断，未运行脚本。请检查服务是否重启或收到 Ctrl+C。")
    if code:
        raise SkillCommandError(failure)


def _declared_packages(content: str, language: str) -> list[str]:
    """从已读 SKILL.md 头部读取当前语言声明。无声明返回空，错误的包列表拒绝安装。"""
    # dependency 属于可选扩展，仅在准备脚本时读取，不影响技能发现。
    header = read_skill_header(BytesIO(content.encode("utf8")))
    metadata = yaml.safe_load(header)
    dependencies = metadata.get("dependency")
    if not isinstance(dependencies, dict) or language not in dependencies:
        return []
    packages = dependencies[language]
    if not isinstance(packages, list) or not all(isinstance(spec, str) for spec in packages):
        raise SkillCommandError("SKILL.md 的语言依赖必须是包名和版本组成的字符串列表。")
    return packages


def _packages(root: Path, python: bool, call: SkillToolCall, instruction: str) -> tuple[str, ...]:
    """读取技能根目录声明或模型选中的已读安装说明，返回经过限制的包规格。无声明时返回空。"""
    manifest = _local_path(root, "requirements.txt" if python else "package.json")
    has_manifest = manifest.is_file()
    if has_manifest:
        if manifest.stat().st_size > 65536:
            raise SkillCommandError("技能依赖清单过大，请检查后重试。")
        text = manifest.read_text(encoding="utf-8-sig")
        if python:
            # 注释和空行不参与安装，禁止嵌套清单与额外索引参数。
            packages = [line.partition("#")[0].strip() for line in text.splitlines()]
            packages = [spec for spec in packages if spec]
        else:
            manifest_data = json.loads(text)
            dependencies = manifest_data.get("dependencies", {}) if isinstance(manifest_data, dict) else None
            if not isinstance(dependencies, dict) or not all(isinstance(v, str) for v in dependencies.values()):
                raise SkillCommandError("package.json 的 dependencies 必须是包名到版本字符串的映射。")
            packages = [f"{name}@{version}" for name, version in dependencies.items()]
    else:
        # 没有独立清单时优先使用明确版本，模型无需把包列表改写为安装命令。
        packages = _declared_packages(call.activation.entry["content"], "python" if python else "javascript")
    if not has_manifest and not packages and instruction:
        # 只使用明确给出的包，不照搬全局安装方式，也不根据 import 猜包名。
        docs = [call.activation.entry["content"], *(v for k, v in call.activation.references.items()
                                                   if k.startswith("references/"))]
        if not any(instruction in (line.strip().strip("`") for line in doc.splitlines()) for doc in docs):
            raise SkillCommandError("无法在已读技能说明中核实依赖安装指令。")
        prefix = r"(?:pip|pip3|uv pip) install " if python else r"npm (?:install|i) (?:(?:-g|--global) )?"
        match = re.fullmatch(prefix + r"(.+)", instruction)
        if not match:
            raise SkillCommandError("该技能的依赖安装方式暂不支持，请确认安装方法。")
        packages = match[1].split()
    pattern = _PY_PACKAGE if python else _JS_PACKAGE
    if any(not pattern.fullmatch(spec) for spec in packages):
        raise SkillCommandError("技能依赖包含不支持的包名、版本或来源，未安装。")
    return tuple(packages)


class LocalScriptEnvironment:
    """封装本机脚本分派、依赖准备与安装，调用方只消费待审阶段和最终输出。"""

    def is_runtime(self, name: str) -> bool:
        """判断程序名是否为已注册解释器，防止普通 CLI 跳过脚本审核。"""
        return any(name in runtime.PROGRAM_NAMES for runtime in _EXECUTORS.values())

    @log_operation("skills.script_prepare")
    def prepare(self, call: SkillToolCall, root: str, network: str) -> CommandStage | None:
        """用原请求、核验目录和网络权限生成安装或执行快照。未支持语言返回空，声明异常时停止。"""
        suffix = Path(call.target).suffix.lower()
        executor = _EXECUTORS.get(suffix)
        if executor is None:
            return None
        action = SkillNextAction.model_validate(call.arguments)
        stage = executor.prepare_script(call.target, action.arguments, root, network)
        python = suffix == ".py"
        try:
            packages = _packages(Path(root), python, call, action.install_command)
            if not packages:
                return stage
            folder = _environment_folder(Path(root), python)
            marker = _local_path(folder, ".skill-packages")
            interpreter = folder / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
            # 仅复用上次安装成功且依赖声明未变的环境。
            if marker.is_file() and marker.read_text(encoding="utf8").splitlines() == list(packages):
                if python and interpreter.is_file():
                    return replace(stage, program=str(interpreter))
                if not python and all((folder / _JS_PACKAGE.fullmatch(spec)["name"] / "package.json").is_file()
                                      for spec in packages):
                    return stage
            installer = local_process.find_program("uv" if python else "npm")
            if not installer:
                raise SkillCommandError("未找到技能依赖安装器，请检查服务 PATH 中的 uv 或 npm。")
            # 这里仅生成安装请求，不创建目录、不联网。安装参数不包含原脚本的用户参数。
            flags = (*_UV_INSTALL, str(folder)) if python else _NPM_INSTALL
            return CommandStage(installer, (*flags, *packages), True, network, root)
        except (OSError, ValueError, yaml.YAMLError) as error:
            raise SkillCommandError("无法读取技能依赖清单或本地环境，请检查格式和目录权限。") from error

    async def execute(self, call: SkillToolCall) -> CommandStage | tuple[int, str, bool]:
        """执行已批准的原调用。安装后交还待审核脚本，运行后返回退出码、输出及认证失败标记。"""
        stage = call.command
        if not stage.install:
            return await local_process.run_process(stage)
        await self._install(stage)
        # 安装结束后复用原脚本和参数；安装失败或无法确认就绪时绝不循环安装。
        ready = self.prepare(call, stage.script_root, stage.network)
        if ready is None or ready.install:
            raise SkillCommandError("安装后未能确认技能环境就绪，未运行脚本。")
        return ready

    @log_operation("skills.script_install")
    async def _install(self, stage: CommandStage) -> None:
        """仅执行已核准的安装快照。成功后记录包规格，失败不进入脚本执行。"""
        root = Path(stage.script_root)
        python = stage.argv[:len(_UV_INSTALL)] == _UV_INSTALL
        folder = _environment_folder(root, python)
        if python and not folder.exists():
            # 显式绑定当前 Python，不发现父项目，不下载额外解释器。
            create = replace(stage, argv=("venv", "--no-config", "--no-project", "--no-python-downloads",
                                          "--python", sys.executable, str(folder)))
            await _run_installer(create, "无法创建技能独立 Python 环境。")
        await _run_installer(stage, "技能依赖安装失败，请检查网络、包版本及运行时兼容性。")
        # 只在安装器成功退出后写入，原请求重新准备时还要核验环境可用。
        packages = stage.argv[len(_UV_INSTALL) + 1:] if python else stage.argv[len(_NPM_INSTALL):]
        _local_path(folder, ".skill-packages").write_text("\n".join(packages), encoding="utf8")
