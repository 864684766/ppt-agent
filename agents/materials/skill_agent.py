"""技能模型只执行受限文本读取，其他操作停在提议阶段。"""

import json
import logging
import re
from types import MappingProxyType

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolCall, ToolMessage
from langchain_core.tools import BaseTool

from diagnostics.operation_logging import log_operation
from models.interaction.ask_user_contract import AskUserInput
from models.skills.read_skill_contract import ReadSkillInput
from models.skills.skill_decision import SkillActivation, SkillNextAction, SkillOperation, build_action_model

logger = logging.getLogger(__name__)


class SkillCallLimitReached(RuntimeError):
    """本次激活已用完显式配置的模型调用预算，尚未得到最终提议。"""


def _check_reference(request: ReadSkillInput, skill_id: str, documents: dict[str, str]) -> None:
    """根据本次入口编号和已读正文检查引用，拒绝跨技能、重复及凭空猜测的路径。"""
    path = request.resource_path
    if request.skill_id != skill_id:
        raise ValueError("技能编号不符。")
    # Windows 下文件名大小写不同也可能指向同一文件。只认可正文中的完整相对路径。
    if any(path.casefold() == known.casefold() for known in documents):
        raise ValueError("不能重复读取同一技能文件。")
    reference = re.compile(r"(?<![\w./\\-])" + re.escape(path) + r"(?![\w./\\-])")
    if not any(reference.search(content) for content in documents.values()):
        raise ValueError("技能正文未引用该文件。")


def _check_reads(calls: list[ToolCall], tool_name: str, skill_id: str,
                 documents: dict[str, str]) -> list[ReadSkillInput]:
    """整批校验调用编号和引用。任何非法请求都在该批第一次读取前失败。"""
    if any(call["name"] != tool_name or not call.get("id") for call in calls):
        raise ValueError("技能调用含未开放的工具或缺少编号。")
    if len({call["id"] for call in calls}) != len(calls):
        raise ValueError("同一批次的读取调用编号重复。")
    requests = [ReadSkillInput.model_validate(call["args"]) for call in calls]
    if len({item.resource_path.casefold() for item in requests}) != len(requests):
        raise ValueError("同一批次重复请求技能文件。")
    for request in requests:
        _check_reference(request, skill_id, documents)
    return requests


def _validate_decision(action: SkillNextAction, kind: str, documents: dict[str, str],
                       user_inputs: tuple[str, ...]) -> SkillNextAction | AskUserInput:
    """校验模型提交的单项提议。脚本必须来自当前技能已读源码，不在这里执行。"""
    # 约束跟随审核方式，给脚本改名也不能绕过已读源码校验。
    if action.subcommand and kind != "command":
        raise ValueError("只有命令可以指定子命令。")
    if kind == "script" and (not action.target.startswith("scripts/") or action.target not in documents):
        raise ValueError("只能提议运行已读取的技能脚本。")
    # 原话必须来自用户。这里只核对出处，参数语义及必填性仍由模型依据文档判断。
    supported = []
    for parameter in action.parameters:
        if (parameter.quote and any(parameter.quote in message for message in user_inputs)
                and parameter.tokens and all(parameter.tokens)):
            supported.append(parameter)
        elif parameter.required:
            # 每次只询问首个缺项，缺参提议不会流入后续操作。
            return AskUserInput(question=f"请提供{parameter.label}。", reason="需要补充技能参数。")
    return action.model_copy(update={"parameters": supported})


class SkillAgent:
    """借用已配置的模型和读取工具，每次调用独立保存对话和文件。"""

    def __init__(self, *, model: BaseChatModel, prompt: str, read_skill: BaseTool,
                 operations: tuple[SkillOperation, ...], max_model_calls: int = 0) -> None:
        """借用模型、提示词和只读工具。operations 同时决定模型枚举和审核清单。max_model_calls 限制每次激活的模型调用次数，0 不限。"""
        if max_model_calls < 0:
            raise ValueError("技能模型调用预算不能为负数。")
        self._max_model_calls = max_model_calls
        # 启动时只生成一次，工作流复用同一份不可变映射。
        self.operations = MappingProxyType({item.name: item for item in operations})
        self._action_model = build_action_model(operations)
        self._model = model.bind_tools([read_skill, self._action_model, AskUserInput])
        self._read_skill = read_skill
        self._prompt = prompt

    @log_operation("agent.SkillAgent.decide")
    async def decide(self, activation: SkillActivation) -> tuple[list[str], SkillNextAction | AskUserInput]:
        """从主 Agent 的入口快照开始，返回已读路径和下一项提议或普通追问。预算耗尽、无效调用或读取失败向上传播。"""
        entry = activation.entry
        documents = {entry["resource_path"]: entry["content"], **activation.references}
        # 续答只补回已读内容，不重新调用读取工具。
        context = {"task": activation.task, "entry": entry, "references": activation.references,
                   "user_inputs": activation.user_inputs}
        messages: list[BaseMessage] = [
            SystemMessage(content=self._prompt),
            HumanMessage(content=json.dumps(context, ensure_ascii=False)),
        ]
        # 每轮要么提交决策，要么读取至少一份新文件。只计模型请求，批量读文件不额外计次。
        model_calls = 0
        while not self._max_model_calls or model_calls < self._max_model_calls:
            model_calls += 1
            reply = await self._model.ainvoke(messages)
            if not isinstance(reply, AIMessage) or reply.invalid_tool_calls or not reply.tool_calls:
                raise ValueError("技能模型未提出有效的读取或决策请求。")
            calls = reply.tool_calls
            if len(calls) == 1 and calls[0]["name"] in {SkillNextAction.__name__, AskUserInput.__name__}:
                # 技能的前置问答可以独立发生，无需构造一个虚假的外部操作。
                if calls[0]["name"] == AskUserInput.__name__:
                    action = AskUserInput.model_validate(calls[0]["args"])
                else:
                    proposal = self._action_model.model_validate(calls[0]["args"])
                    kind = self.operations[proposal.operation].kind if proposal.operation != "finish" else "finish"
                    action = _validate_decision(proposal, kind, documents, activation.user_inputs)
                if isinstance(action, AskUserInput):
                    # 暂停时才保留附属文本，供同一个问题的回答复用。
                    activation.references.update({path: body for path, body in documents.items()
                                                  if path != entry["resource_path"]})
                    logger.info("event=skill_clarification resource_count=%d", len(documents) - 1)
                    return list(documents), action
                logger.info("event=skill_decision operation_kind=%s resource_count=%d model_calls=%d",
                            action.operation, len(documents) - 1, model_calls)
                return list(documents), action

            # 仅当模型请求尚未读取的附属文件时，才把真实工具结果加入下一轮上下文。
            messages.append(reply)
            messages.extend(await self._read_references(calls, entry["skill_id"], documents))
        # 仅配置了正数预算时才会抵达此处，不能把已读到部分资料当成完成。
        raise SkillCallLimitReached("技能模型调用次数已达配置上限。")

    async def _read_references(self, calls: list[ToolCall], skill_id: str,
                               documents: dict[str, str]) -> list[ToolMessage]:
        """先按已读记录校验整批请求，再读取新文件、更新记录并配对返回。非法请求或读取失败中止。"""
        requests = _check_reads(calls, self._read_skill.name, skill_id, documents)
        results = []
        for call, request in zip(calls, requests, strict=True):
            # 追踪名称只使用已通过校验的目录类别，不拼接文件名或任务内容。
            folder = request.resource_path.partition("/")[0]
            resource = await self._read_skill.ainvoke(request.model_dump(), config={"run_name": f"read_skill.{folder}"})
            documents[request.resource_path] = resource["content"]
            results.append(ToolMessage(content=json.dumps(resource, ensure_ascii=False),
                                       tool_call_id=call["id"], name=call["name"]))
        return results
