"""工作流只依赖宿主提供的两项受控能力，不接触命令行或绝对路径。"""

from typing import Protocol

from models.skills.skill_plan import SkillCall


class SkillExecutor(Protocol):
    """调用方必须先按当前操作取得授权。"""

    async def execute(self, skill_id: str, call: SkillCall) -> str:
        """根据技能编号及已批准的参数执行计算，返回输出，未登记或运行失败抛出异常。"""
        ...

    def save(self, report: str) -> str:
        """把已批准的计算结果写入新文件，返回相对路径，失败时不得覆盖旧文件。"""
        ...
