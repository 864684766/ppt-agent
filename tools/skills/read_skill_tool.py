"""read_skill的LangChain入口，读取能力通过协议注入。"""


import asyncio

from langchain.tools import tool
from langchain_core.tools import BaseTool, ToolException

from diagnostics.operation_logging import log_operation
from domain.skills.skill_reader_contract import SkillReadError, SkillReader
from models.skills.read_skill_contract import ReadSkillInput, ReadSkillOutput


def create_read_skill_tool(*, reader: SkillReader) -> BaseTool:
    """闭包保存宿主提供的读取器，技能编号和相对路径由调用方提供。"""

    @tool("read_skill", args_schema=ReadSkillInput, description=(
        "按 list_skills 的 skill_id 读取一份技能文本。默认读取含 YAML 头部的完整 SKILL.md，"
        "首次激活只传 skill_id。已接收入口后，指定 resource_path 按需读取同一技能内的参考文本或脚本源码（最多 64 KiB）。"
        "返回 skill_id（编号）、resource_path（实际相对路径）和 content（正文）。不执行脚本。"
    ))
    @log_operation("tool.read_skill")
    async def read_skill(skill_id: str, resource_path: str = "SKILL.md") -> ReadSkillOutput:
        """线程执行本地读取以避免阻塞事件循环，公开错误转换为ToolException。"""
        try:
            content = await asyncio.to_thread(reader.read, skill_id=skill_id, resource_path=resource_path)
        except SkillReadError as error:
            raise ToolException(str(error)) from None
        return {"skill_id": skill_id, "resource_path": resource_path, "content": content}

    return read_skill
