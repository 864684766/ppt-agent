"""技能模型按需读取资源，外部工具经工作流审核后执行并回传结果。"""

from collections.abc import Awaitable, Callable
from dataclasses import replace
from itertools import groupby
import json
import logging
from types import MappingProxyType

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolCall, ToolMessage
from langchain_core.tools import BaseTool

from domain.skills.skill_command import SkillArgumentError, SkillCommandRunner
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
    if action.install_command and kind not in {"command", "script"}:
        raise ValueError("只有命令和脚本可以指定安装方式。")
    # 命令只能指向程序名，脚本相对路径必须走单独的脚本审核规则。
    if kind == "command" and ("/" in action.target or "\\" in action.target):
        raise ValueError("命令目标只允许程序名。")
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
                 search_tool: BaseTool | None = None, search_endpoint: str = "",
                 command_runner: SkillCommandRunner | None = None,
                 api_get: Callable[[SkillNextAction], Awaitable[object]] | None = None) -> None:
        """按 operations 绑定读取、决策与可选搜索工具，调用预算 max_model_calls 为 0 时不限。

        search_tool 和 search_endpoint 须由宿主从同一配置注入。command_runner 未提供时只审核命令提议。
        """
        if max_model_calls < 0:
            raise ValueError("技能模型调用预算不能为负数。")
        # api_get 由宿主注入，测试时可替换成离线查询。
        self._api_get = api_get
        self._command_runner = command_runner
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
        # 模型可以直接回答。仅在有外部提议能力时提供对应的操作契约。
        tools = [read_skill, self._action_model, AskUserInput] if self._action_model else [read_skill, AskUserInput]
        self._model = model.bind_tools([*tools, *(tool for tool, _ in self._tools.values())])
        self._read_skill = read_skill
        self._prompt = prompt

    def _prepare_call(self, call: ToolCall, activation: SkillActivation,
                      action: SkillNextAction | None = None) -> SkillToolCall:
        """从真实工具契约取得参数与宿主目标。缺编号、重复请求或预算不足时不发出请求。"""
        if self._max_model_calls and activation.model_calls >= self._max_model_calls:
            raise SkillCallLimitReached("没有可用于处理工具结果的模型调用预算。")
        if action is None:
            tool, target = self._tools[call["name"]]
            operation = tool.name
            arguments = tool.get_input_schema().model_validate(call["args"]).model_dump(mode="json")
        else:
            # 命令参数已经过技能模型契约及用户原话核验，复用裁剪后的参数。
            operation, target = action.operation, action.target
            arguments = action.model_dump(mode="json")
        # 不重复提交已返回的相同请求，失败后也不能自动原样重试。
        if any(previous.operation == call["name"] and previous.arguments == arguments
               for previous in activation.results):
            raise ValueError("请复用已有工具结果。")
        return SkillToolCall(operation, target, arguments, call["id"], activation)

    @staticmethod
    def _advance(activation: SkillActivation, pending: tuple[SkillToolCall | SkillToolResult, ...]) -> SkillActivation | SkillToolCall:
        """按原顺序收集内部结果，遇到下一项外部请求就交回工作流重新审核，批次完成才允许调用模型。"""
        for index, item in enumerate(pending):
            if isinstance(item, SkillToolCall):
                return replace(item, activation=activation, remaining=pending[index + 1:])
            activation = replace(activation, results=(*activation.results, item))
        return activation

    @log_operation("agent.SkillAgent.execute_approved")
    async def execute_approved(self, call: SkillToolCall) -> SkillActivation | SkillToolCall:
        """仅消费当前获准调用。安装后仍审原命令，同批剩余调用不继承本次授权。"""
        name = SkillNextAction.__name__
        if call.command:
            try:
                output = await self._command_runner.execute(call)
                if not isinstance(output, str):
                    return replace(call, command=output)
                content, failed = output, False
            except SkillArgumentError as error:
                # 只将可修正的参数错误交回模型，其他本机异常仍终止任务。
                content, failed = str(error), True
        else:
            if call.operation in self._tools:
                name = call.operation
            content, failed = await self._query(call)
        result = SkillToolResult(call.call_id, name, call.arguments, content, failed, call.batch_id)
        logger.info("event=skill_tool_result operation_kind=%s failed=%s", call.operation, failed)
        return self._advance(call.activation, (result, *call.remaining))

    async def _query(self, call: SkillToolCall) -> tuple[str, bool]:
        """检查批准目标并调用搜索或公开 API，返回 JSON 或安全错误，取消直接传播。"""
        if self.operations[call.operation].kind == "network":
            action = self._action_model.model_validate(call.arguments)
            if not self._api_get or action.target != call.target or action.operation != call.operation:
                raise ValueError("已审核的接口目标发生变化。")
            request = self._api_get(action)
        else:
            tool, endpoint = self._tools[call.operation]
            if call.target != endpoint:
                raise ValueError("已审核的工具目标发生变化。")
            request = tool.ainvoke(call.arguments)
        try:
            return json.dumps(await request, ensure_ascii=False), False
        except Exception as error:
            logger.warning("event=skill_tool_failed location=%s", safe_error_location(error))
            return "工具调用失败，未获得有效资料。不要重复同一请求或推测结果。", True

    async def _external(self, raw: ToolCall, activation: SkillActivation,
                        documents: dict[str, str]) -> SkillToolCall | SkillNextAction | SkillToolResult | AskUserInput:
        """校验一项模型请求。仅探测本机程序，不在整批核验和授权前发起外部调用。"""
        if raw["name"] in self._tools:
            return self._prepare_call(raw, activation)
        if raw["name"] != SkillNextAction.__name__ or not self._action_model:
            raise ValueError("未启用的技能操作。")
        proposal = self._action_model.model_validate(raw["args"])
        kind = self.operations[proposal.operation].kind
        action = _validate_decision(proposal, kind, documents, activation.user_inputs)
        if isinstance(action, AskUserInput):
            return action
        if kind == "network" and self._api_get:
            return self._prepare_call(raw, activation, action)
        if self._command_runner and kind in {"command", "script"}:
            call = self._prepare_call(raw, activation, action)
            stage = await self._command_runner.prepare(call)
            # 由运行环境判断脚本支持情况，未接入的语言沿用只审核流程。
            if stage is None:
                return action
            if isinstance(stage, str):
                return SkillToolResult(call.call_id, raw["name"], call.arguments, stage, True)
            return replace(call, command=stage)
        # 未接线的操作只能独立审核提议，不伪造执行结果。
        return action

    async def _batch(self, calls: list[ToolCall], activation: SkillActivation, model_calls: int,
                     documents: dict[str, str]) -> SkillActivation | SkillToolCall | AskUserInput | SkillNextAction:
        """核验整批编号，内部读取与外部调用按原编号配对。用户追问必须单独提出。"""
        ids = [call.get("id") for call in calls]
        if not all(ids) or len(set(ids)) != len(ids) or any(old.call_id in ids for old in activation.results):
            raise ValueError("工具调用编号缺失或重复。")
        if len(calls) == 1 and calls[0]["name"] == AskUserInput.__name__:
            return AskUserInput.model_validate(calls[0]["args"])
        pending: list[SkillToolCall | SkillToolResult] = []
        reads = [call for call in calls if call["name"] == self._read_skill.name]
        prior_docs = documents.copy() if reads else documents
        read_results = iter(await self._read_references(reads, activation.entry["skill_id"], documents))
        # 同批共享一份快照。操作只能依赖本轮开始前已读的内容。
        snapshot = replace(activation, model_calls=model_calls, references={
            path: body for path, body in documents.items() if path != activation.entry["resource_path"]})
        for raw in calls:
            if raw["name"] == self._read_skill.name:
                message = next(read_results)
                item = SkillToolResult(raw["id"], raw["name"], raw["args"], message.content, False)
            else:
                item = await self._external(raw, snapshot, prior_docs)
            if isinstance(item, AskUserInput):
                return item
            if isinstance(item, SkillNextAction):
                if len(calls) != 1:
                    raise ValueError("尚未接入执行的操作不能与其他工具混用。")
                return item
            if any(old.operation == item.operation and old.arguments == item.arguments for old in pending):
                raise ValueError("同一批次不能重复提交相同请求。")
            pending.append(replace(item, batch_id=ids[0]))
        return self._advance(snapshot, tuple(pending))

    @log_operation("agent.SkillAgent.decide")
    async def decide(self, activation: SkillActivation) -> tuple[list[str], str | SkillNextAction | SkillToolCall | AskUserInput]:
        """从主 Agent 的入口快照开始，返回已读路径及最终正文、下一项提议或普通追问。预算耗尽、无效调用或读取失败向上传播。"""
        original = activation
        entry = activation.entry
        documents = {entry["resource_path"]: entry["content"], **activation.references}
        # 续答只补回已读内容，不重新调用读取工具。
        context = {"task": activation.task, "entry": entry, "references": activation.references,
                   "user_inputs": activation.user_inputs}
        messages: list[BaseMessage] = [
            SystemMessage(content=self._prompt),
            HumanMessage(content=json.dumps(context, ensure_ascii=False)),
        ]
        # 一条模型消息对应同批所有工具结果。每个编号各回传一次，批内不能插入其他模型消息。
        for _, group in groupby(activation.results, key=lambda result: result.batch_id or result.call_id):
            batch = list(group)
            messages.append(AIMessage(content="", tool_calls=[
                ToolCall(name=item.operation, args=item.arguments, id=item.call_id) for item in batch]))
            messages.extend(ToolMessage(content=item.content, name=item.operation, tool_call_id=item.call_id,
                                        status="error" if item.failed else "success") for item in batch)
        model_calls = activation.model_calls
        while not self._max_model_calls or model_calls < self._max_model_calls:
            model_calls += 1
            reply = await self._model.ainvoke(messages)
            # 无效调用不能被同一条消息的文字掩盖。有效工具请求优先，只有纯正文才结束循环。
            if not isinstance(reply, AIMessage) or reply.invalid_tool_calls:
                raise ValueError("技能模型消息或工具调用无效。")
            calls = reply.tool_calls
            if not calls:
                # LangChain 的 text 同时支持字符串和文本块，不把思考内容当作答案。
                answer = reply.text.strip()
                if not answer:
                    raise ValueError("技能模型没有返回正文或工具调用。")
                logger.info("event=skill_answer model_calls=%d resource_count=%d", model_calls, len(documents) - 1)
                return list(documents), answer
            if all(call["name"] == self._read_skill.name for call in calls):
                # 纯读取在当前对话内完成，后续恢复只保留已读文档。
                messages.append(reply)
                messages.extend(await self._read_references(calls, entry["skill_id"], documents))
                continue
            decision = await self._batch(calls, activation, model_calls, documents)
            if isinstance(decision, SkillActivation):
                # 本批只有内部检查结果，例如命令缺失。无需外部授权，直接反馈给当前模型。
                messages.append(reply)
                messages.extend(ToolMessage(content=item.content, name=item.operation, tool_call_id=item.call_id,
                                            status="error" if item.failed else "success")
                                for item in decision.results[len(activation.results):])
                activation = decision
                continue
            if isinstance(decision, AskUserInput):
                original.references.update({path: body for path, body in documents.items()
                                              if path != entry["resource_path"]})
                logger.info("event=skill_clarification resource_count=%d", len(documents) - 1)
            else:
                logger.info("event=skill_decision operation_kind=%s batch_size=%d model_calls=%d",
                            decision.operation, len(calls), model_calls)
            return list(documents), decision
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
