"""read_skill_resource的LangChain薄入口。"""

import asyncio

from langchain.tools import tool
from langchain_core.tools import BaseTool, ToolException

from diagnostics.operation_logging import log_operation
from domain.skills.skill_resource_reader_contract import SkillResourceReadError, SkillResourceReader
from models.skills.read_skill_resource_contract import ReadSkillResourceInput, ReadSkillResourceOutput


def create_read_skill_resource_tool(*, reader: SkillResourceReader) -> BaseTool:
    """绑定宿主资源读取器，模型只能传技能编号和相对资源路径。"""

    @tool(
        "read_skill_resource",
        args_schema=ReadSkillResourceInput,
        description=(
            "按需读取已选技能目录内的一个Markdown或文本参考资源。"
            "resource_path必须是技能说明中的相对路径，例如references/FORMULAS.md。"
            "返回skill_id（技能编号）、resource_path（相对路径）及content（最多64 KiB文本），不执行脚本，不访问技能目录外的文件。"
        ),
    )
    @log_operation("tool.read_skill_resource")
    async def read_skill_resource(skill_id: str, resource_path: str) -> ReadSkillResourceOutput:
        """在线程中执行文件读取，避免同步磁盘操作阻塞异步事件循环。"""
        try:
            content = await asyncio.to_thread(
                reader.read, skill_id=skill_id, resource_path=resource_path
            )
        except SkillResourceReadError as error:
            raise ToolException(str(error)) from None
        return {"skill_id": skill_id, "resource_path": resource_path, "content": content}

    return read_skill_resource

