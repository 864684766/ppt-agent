"""本机只启动审核过的计算脚本。临时目录和 Python 隔离选项不等于操作系统沙箱。"""

import asyncio
import hashlib
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from diagnostics.operation_logging import log_operation
from domain.skills.skill_operations import DIGEST, SCRIPT, check_call
from models.skills.skill_plan import SkillCall


class LocalSkillExecutor:
    """执行器由工作流持有，不向模型提供直接调用入口。"""

    def __init__(self, directory: Path) -> None:
        """directory 是宿主给定的 skills 根目录，报告单独放在项目 data 下。"""
        self._root = directory.resolve()

    def _verified_source(self, skill_id: str) -> bytes:
        """按已校验的技能编号读取有限字节，返回通过摘要核对的源码快照，拒绝链接和改版。"""
        path = self._root
        for part in (skill_id, *SCRIPT.split("/")):
            path /= part
            if path.is_symlink() or path.is_junction():
                raise ValueError("脚本路径不允许链接。")
        if not path.is_file() or not path.resolve().is_relative_to(self._root):
            raise ValueError("脚本路径无效。")
        with path.open("rb") as stream:
            source = stream.read(65537).replace(b"\r\n", b"\n")
        if hashlib.sha256(source).hexdigest() != DIGEST:
            raise ValueError("脚本版本未审核。")
        return source

    @log_operation("skills.LocalSkillExecutor.execute")
    async def execute(self, skill_id: str, call: SkillCall) -> str:
        """接收工作流批准的技能编号及操作，返回标准输出。超时、非零退出或取消均不重试。"""
        check_call(skill_id, call)
        source = await asyncio.to_thread(self._verified_source, skill_id)
        # Windows 上某些 Uvicorn 启动方式使用 Selector 循环，它没有子进程接口。
        # 此时在专用线程中建立支持子进程的循环。请求取消后线程仍受同一超时上限约束。
        if os.name == "nt" and isinstance(asyncio.get_running_loop(), asyncio.SelectorEventLoop):
            return await asyncio.to_thread(asyncio.run, self._run(source, call),
                                           loop_factory=asyncio.ProactorEventLoop)
        return await self._run(source, call)

    async def _run(self, source: bytes, call: SkillCall) -> str:
        """把已审核源码和校验后的参数交给独立解释器，返回短文本。异常退出会回收子进程。"""
        # 从标准输入执行刚才核验的同一份字节，避免按文件名再次打开时内容已被替换。
        # -I 忽略用户环境与当前目录，-S 跳过第三方启动代码，-B 禁止写字节码。
        with TemporaryDirectory() as workspace:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-I", "-S", "-B", "-X", "utf8", "-", call.operation, *call.arguments,
                cwd=workspace, env={"SystemRoot": os.environ["SystemRoot"]} if os.name == "nt" else {},
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            try:
                async with asyncio.timeout(5):
                    # 已审核脚本只产生固定行数的短文本。超过上限立即关闭进程，不累计任意输出。
                    proc.stdin.write(source)
                    await proc.stdin.drain()
                    proc.stdin.close()
                    output = bytearray()
                    while chunk := await proc.stdout.read(1024):
                        output.extend(chunk)
                        if len(output) > 8192:
                            raise ValueError("脚本输出超过 8 KiB。")
                    if await proc.wait() or not output.strip():
                        raise ValueError("脚本未返回可用结果。")
                    return output.decode("utf-8").replace("\r\n", "\n")
            finally:
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass  # 检查和终止之间进程可能已自行退出。
                    await proc.wait()

    @log_operation("skills.LocalSkillExecutor.save")
    def save(self, report: str) -> str:
        """只将已批准的计算输出写入新文件，返回项目相对路径。目录异常或重名时失败。"""
        folder = self._root.parent
        for part in ("data", "skill-reports"):
            folder /= part
            folder.mkdir(exist_ok=True)
            if folder.is_symlink() or folder.is_junction() or folder.resolve() != folder:
                raise ValueError("报告目录不可用。")
        target = folder / f"{uuid4().hex}.txt"
        # x 模式只允许新建，永远不覆盖已有报告。
        with target.open("x", encoding="utf-8") as stream:
            stream.write(report)
        return target.relative_to(self._root.parent).as_posix()
