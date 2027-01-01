"""本机进程查找和执行。只在授权后启动进程，不具备文件或网络隔离能力。"""

import asyncio
import logging
import os
from pathlib import Path
import re
import shutil
import sys
from tempfile import TemporaryDirectory

from diagnostics.operation_logging import log_operation
from domain.skills.skill_command import SkillArgumentError, SkillCommandError
from models.skills.skill_decision import CommandStage

logger = logging.getLogger(__name__)


def find_program(name: str) -> str:
    """只从 PATH 查找独立程序，忽略工作目录和相对路径。找不到时返回空字符串。"""
    for folder in os.get_exec_path():
        if not Path(folder).is_absolute() or Path(folder) == Path.cwd():
            continue
        path = shutil.which(name, path=folder)
        if path and Path(path).parent == Path(folder):
            return path
    return ""


@log_operation("skills.local_process")
async def run_process(stage: CommandStage) -> tuple[int, str, bool]:
    """Windows 的 Selector 循环不支持子进程，仅在这种宿主下借用独立的 Proactor 循环。"""
    if sys.platform != "win32" or not isinstance(asyncio.get_running_loop(), asyncio.SelectorEventLoop):
        return await _run_process(stage)

    # 不替换 Web 服务的事件循环。取消时通知工作线程终止进程，等它完成资源清理。
    loop = asyncio.ProactorEventLoop()
    task = loop.create_task(_run_process(stage))
    worker = asyncio.create_task(asyncio.to_thread(loop.run_until_complete, task))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        loop.call_soon_threadsafe(task.cancel)
        await worker
        raise
    finally:
        loop.close()


async def _run_process(stage: CommandStage) -> tuple[int, str, bool]:
    """在独立临时目录运行 CLI，技能脚本使用核验过的技能目录。返回退出码、正文和认证错误标记。"""
    # 只保留系统运行和用户级包管理所需变量，不复制服务密钥。
    allowed = {"PATH", "PATHEXT", "SYSTEMROOT", "COMSPEC", "TEMP", "TMP", "HOME", "USERPROFILE",
               "APPDATA", "LOCALAPPDATA", "LANG", "USER", "USERNAME"}
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    # 在基础环境上合并宿主准备的专属变量，不继承服务端其他配置。
    env.update(stage.environment)
    with TemporaryDirectory(prefix="skill-cli-") as work:
        process = await asyncio.create_subprocess_exec(
            stage.program, *stage.argv, env=env, cwd=stage.script_root or work, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            async with asyncio.timeout(120):
                # 同时消费两个管道，避免错误流写满后阻塞。超限不把截断结果交给模型。
                async def collect(stream: asyncio.StreamReader) -> str:
                    """逐块读取单个输出管道，最多接收 512 KiB。"""
                    output = bytearray()
                    while chunk := await stream.read(65536):
                        output.extend(chunk)
                        if len(output) > 524288:
                            raise SkillCommandError("命令输出过大，请缩小请求范围。")
                    return output.decode("utf-8", "replace").strip()

                output, error = await asyncio.gather(collect(process.stdout), collect(process.stderr))
                code = await process.wait()
                logger.info("event=skill_process_exit code=%d install=%s", code, stage.install)
                # 只识别明确认证错误，不能将所有进程失败都解释为缺密钥。
                auth_failed = bool(re.search(
                    r'(?i)\b(?:unauthorized|invalid[_ ]api[_ ]key|missing[_ ]api[_ ]key|authentication failed)\b'
                    r'|"(?:code|status)"\s*:\s*"?401\b|(?:api[_ ]?key|token) (?:is )?required',
                    error + "\n" + output))
                # 参数解析失败时只提取规范的选项名，不向模型转发 stderr、参数值或环境信息。
                if code and not stage.install and not auth_failed:
                    missing = re.search(
                        r"""(?im)^(?:error: )?(?:required option ['"]|the following arguments are required: )"""
                        r"""(--[A-Za-z][A-Za-z0-9_-]{0,79})(?=[ '"<,]|$)""", error)
                    if missing:
                        raise SkillArgumentError(f"命令缺少必填选项 {missing[1]}，请对照已读参数说明修正。")
                    # 只提示程序报告的通用限流信号，不外传原始错误、链接或参数，也不自动重试。
                    if re.search(r"限流|请求过多|too many requests|rate limit(?:ed| exceeded)?", error, re.I):
                        raise SkillCommandError(f"程序报告可能受到请求频率限制（退出码 {code}），请稍后重试。")
                return code, output, auth_failed
        finally:
            # 超时、取消和读取失败均终止直接子进程，已经产生的安装效果无法回滚。
            if process.returncode is None:
                process.kill()
                await process.wait()
