"""技能模型按需读取资源，外部工具经工作流审核后执行并回传结果。"""

from dataclasses import replace
import json
import logging
from types import MappingProxyType

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolCall, ToolMessage
from langchain_core.tools import BaseTool

from diagnostics.operation_logging import log_operation, safe_error_location
from models.interaction.ask_user_contract import AskUserInput
from models.skills.read_skill_contract import ReadSkillInput
from models.skills.skill_decision import (
    SkillActivation, SkillNextAction, SkillOperation, SkillToolCall, SkillToolResult, build_action_model,
)

logger = logging.getLogger(__name__)


class SkillCallLimitReached(RuntimeError):
    """本次激活已用完显式配置的模型调用预算，尚未得到最终提议。"""


def _check_reads(calls: list[ToolCall], tool_name: str, skill_id: str,
                 documents: dict[str, str]) -> list[ReadSkillInput]:
    """读取前检查整批调用编号、技能归属及重复路径。文件是否可读由读取器判断。"""
    if any(call["name"] != tool_name or not call.get("id") for call in calls):
        raise ValueError("技能调用含未开放的工具或缺少编号。")
    if len({call["id"] for call in calls}) != len(calls):
        raise ValueError("同一批次的读取调用编号重复。")
    requests = [ReadSkillInput.model_validate(call["args"]) for call in calls]
    # Windows 下路径大小写不同也可能指向同一文件。已读和同批请求统一去重。
    seen = {path.casefold() for path in documents}
    for request in requests:
        if request.skill_id != skill_id:
            raise ValueError("技能编号不符。")
        path = request.resource_path.casefold()
        if path in seen:
            raise ValueError("不能重复读取同一技能文件。")
        seen.add(path)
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
                 operations: tuple[SkillOperation, ...], max_model_calls: int = 0,
                 search_tool: BaseTool | None = None, search_endpoint: str = "") -> None:
        """按 operations 绑定读取、决策与可选搜索工具，调用预算 max_model_calls 为 0 时不限。

        search_tool 和 search_endpoint 须由宿主从同一配置注入。缺少实现时不开放对应工具。
        """
        if max_model_calls < 0:
            raise ValueError("技能模型调用预算不能为负数。")
        self._max_model_calls = max_model_calls
        # 启动时只生成一次，工作流复用同一份不可变映射。
        # 真实工具直接暴露自己的参数契约，不重复放入 SkillNextAction 的提议枚举。
        proposals = tuple(item for item in operations if item.kind != "search")
        self._tools: dict[str, tuple[BaseTool, str]] = {}
        if search_tool is not None and search_endpoint:
            for rule in operations:
                if rule.kind == "search":
                    self._tools[rule.name] = (search_tool.model_copy(update={"name": rule.name}), search_endpoint)
        self.operations = MappingProxyType({item.name: item for item in operations
                                            if item.kind != "search" or item.name in self._tools})
        self._action_model = build_action_model(proposals)
        self._model = model.bind_tools([read_skill, self._action_model, AskUserInput,
                                        *(tool for tool, _ in self._tools.values())])
        self._read_skill = read_skill
        self._prompt = prompt

    def _prepare_call(self, call: ToolCall, activation: SkillActivation) -> SkillToolCall:
        """从真实工具契约取得参数与宿主目标。缺编号、重复请求或预算不足时不发出请求。"""
        tool, target = self._tools[call["name"]]
        if not call.get("id"):
            raise ValueError("外部工具调用缺少编号。")
        if self._max_model_calls and activation.model_calls >= self._max_model_calls:
            raise SkillCallLimitReached("没有可用于处理工具结果的模型调用预算。")
        arguments = tool.get_input_schema().model_validate(call["args"]).model_dump(mode="json")
        # 不重复提交已返回的相同请求，失败后也不能自动原样重试。
        if any(previous.call_id == call["id"] or
               (previous.operation == tool.name and previous.arguments == arguments)
               for previous in activation.results):
            raise ValueError("请复用已有工具结果。")
        return SkillToolCall(tool.name, target, arguments, call["id"], activation)

    @log_operation("agent.SkillAgent.execute_approved")
    async def execute_approved(self, call: SkillToolCall) -> SkillActivation:
        """只执行工作流已放行的原调用。目标变化中止，工具失败反馈安全摘要，取消继续传播。"""
        tool, endpoint = self._tools[call.operation]
        if call.target != endpoint:
            raise ValueError("已审核的工具目标发生变化。")
        try:
            output = await tool.ainvoke(call.arguments)
            content = json.dumps(output, ensure_ascii=False)
            failed = False
        except Exception as error:
            # 工具异常可能包含请求地址、用户数据或认证信息，不向模型传递原文。
            logger.warning("event=skill_tool_failed location=%s", safe_error_location(error))
            content = "工具调用失败，未获得有效资料。不要重复同一请求或推测结果。"
            failed = True
        result = SkillToolResult(call.call_id, call.operation, call.arguments, content, failed)
        logger.info("event=skill_tool_result operation_kind=%s failed=%s", call.operation, failed)
        return replace(call.activation, results=(*call.activation.results, result))

    @log_operation("agent.SkillAgent.decide")
    async def decide(self, activation: SkillActivation) -> tuple[list[str], SkillNextAction | SkillToolCall | AskUserInput]:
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
        # 只重建已完成的工具问答对，按原调用编号把真实结果交还模型。
        for result in activation.results:
            messages.append(AIMessage(content="", tool_calls=[ToolCall(
                name=result.operation, args=result.arguments, id=result.call_id)]))
            messages.append(ToolMessage(content=result.content, name=result.operation, tool_call_id=result.call_id,
                                        status="error" if result.failed else "success"))
        model_calls = activation.model_calls
        while not self._max_model_calls or model_calls < self._max_model_calls:
            model_calls += 1
            reply = await self._model.ainvoke(messages)
            if not isinstance(reply, AIMessage) or reply.invalid_tool_calls or not reply.tool_calls:
                raise ValueError("技能模型未提出有效的读取或决策请求。")
            calls = reply.tool_calls
            if len(calls) == 1 and calls[0]["name"] in self._tools:
                # 离开模型循环之前保存现场，resume 不会再次选择技能或读取相同文件。
                pending = replace(activation, model_calls=model_calls,
                                  references={p: body for p, body in documents.items() if p != entry["resource_path"]})
                return list(documents), self._prepare_call(calls[0], pending)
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
