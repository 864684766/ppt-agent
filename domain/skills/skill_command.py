"""技能命令执行边界，隔离进程实现与模型调用。"""

from typing import Protocol

from models.skills.skill_decision import CommandStage, SkillToolCall


class SkillCommandError(RuntimeError):
    """仅携带可公开给客户端的固定错误提示，不包含原始进程输出。"""


class SkillArgumentError(RuntimeError):
    """程序明确拒绝参数，允许将不含用户数据的错误摘要交回模型。"""


class SkillCommandRunner(Protocol):
    """宿主负责检查命令、安装验证和执行，所有外部动作都在审核后发生。"""

    async def prepare(self, call: SkillToolCall) -> CommandStage | str:
        """检查原始请求和本地可用性，返回待审批阶段或缺少工具的提示。配置不足时给出安全提示。"""
        ...

    async def execute(self, call: SkillToolCall) -> CommandStage | str:
        """执行已批准的阶段，安装后返回待审运行阶段，查询后返回公开输出。"""
        ...
