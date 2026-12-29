"""模型根据已读取的技能说明逐轮选择参考文本，调用历史仅在本次运行内有效。"""

import json
import logging
import re

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import BaseTool

from diagnostics.operation_logging import log_operation
from models.skills.read_skill_resource_contract import ReadSkillResourceInput

logger = logging.getLogger(__name__)
MAX_RESOURCES = 8  # 限制一次任务的读取次数，防止循环引用持续消耗模型上下文。


class SkillAgent:
    """使用宿主提供的模型和只读工具。目录与资源生命周期由宿主管理。"""

    def __init__(self, *, model: BaseChatModel, prompt: str, entry: BaseTool, resource: BaseTool) -> None:
        """注入聊天模型、系统指令、入口与资源工具。绑定只声明工具，不执行读取。"""
        self._model = model.bind_tools([resource])
        self._prompt = prompt
        self._entry = entry
        self._resource = resource

    @log_operation("agent.SkillAgent.read_instructions")
    async def read_instructions(self, skill_id: str, question: str) -> list[str]:
        """按已匹配编号和本轮要求读取说明，返回实际读到的路径。非法调用或工具失败向上传播。"""
        entry = await self._entry.ainvoke({"skill_id": skill_id})
        documents = {"SKILL.md": entry["content"]}
        messages: list[BaseMessage] = [
            SystemMessage(content=self._prompt),
            HumanMessage(content=json.dumps({"用户要求": question, "技能入口": entry}, ensure_ascii=False)),
        ]
        while True:
            # 模型返回调用意图，只有宿主校验并执行后，下一轮才会看到真实文件内容。
            reply = await self._model.ainvoke(messages)
            if not isinstance(reply, AIMessage) or reply.invalid_tool_calls:
                raise ValueError("技能工具调用格式无效。")
            if not reply.tool_calls:
                logger.info("event=skill_read_finished resource_count=%d", len(documents) - 1)
                return list(documents)
            messages.append(reply)
            for call in reply.tool_calls:
                if call["name"] != self._resource.name or not call.get("id"):
                    raise ValueError("未知工具或缺少调用编号。")
                arguments = ReadSkillResourceInput.model_validate(call["args"])
                self._check_reference(skill_id, arguments, documents)
                resource = await self._resource.ainvoke(arguments.model_dump())
                documents[arguments.resource_path] = resource["content"]
                # 工具消息用原始调用编号配对，模型才能区分同一轮请求的多个文件。
                messages.append(ToolMessage(content=json.dumps(resource, ensure_ascii=False),
                                            tool_call_id=call["id"], name=self._resource.name))

    @staticmethod
    def _check_reference(skill_id: str, arguments: ReadSkillResourceInput, documents: dict[str, str]) -> None:
        """核对当前技能、模型参数与已读文件的完整引用。跨技能、重复或超限请求在读取前拒绝。"""
        path = arguments.resource_path
        if arguments.skill_id != skill_id or path in documents or len(documents) - 1 >= MAX_RESOURCES:
            raise ValueError("技能编号不符、资源重复或超过读取上限。")
        # 只允许入口或已读文本明确提及的路径，不能凭用户消息或模型猜测扩展读取范围。
        reference = re.compile(r"(?<![\w./-])" + re.escape(path) + r"(?![\w./-])")
        if not any(reference.search(content) for content in documents.values()):
            raise ValueError("未找到该技能资源的引用。")
