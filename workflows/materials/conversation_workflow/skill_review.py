"""技能提议的权限审核。只消费原请求，不执行模型提供的命令。"""

from collections import OrderedDict
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import replace
import logging
from ntpath import isreserved
from pathlib import PureWindowsPath
import re
from subprocess import list2cmdline
from urllib.parse import urlsplit

from models.materials.material_collection_state import MaterialCollectionState
from models.skills.skill_review import PendingSkillReview, SkillAccess
from models.skills.skill_decision import SkillNextAction, SkillOperation, SkillToolCall
from workflows.materials.conversation_workflow.access_permissions import request_access, request_file_access

logger = logging.getLogger(__name__)


def _file_target(target: str) -> str:
    """仅接收明确的 Windows 本地文件路径，拒绝设备名、共享路径及歧义片段。此处不访问磁盘。"""
    path = PureWindowsPath(target)
    if (not path.is_absolute() or len(path.drive) != 2 or not path.name or target.endswith(("/", "\\"))
            or isreserved(target) or ".." in path.parts):
        raise ValueError("需要明确的本地文件路径。")
    return path.as_posix()


# 由宿主工具适配器解析实际访问，技能名称、显示标签都不决定权限。
AccessResolver = Callable[[SkillNextAction | SkillToolCall, SkillOperation], tuple[SkillAccess, ...]]


def resolve_access(action: SkillNextAction | SkillToolCall, rule: SkillOperation) -> tuple[SkillAccess, ...]:
    """按宿主规则 rule 从提议 action 解析可确认的访问。命令只审核调用本身，不推测其联网和文件行为。"""
    operation, target = action.operation, action.target
    if rule.kind in {"command", "script"} and isinstance(action, SkillToolCall) and action.command:
        # 展示实际程序与参数边界。本机无法约束子进程，不能把一次调用批准当作联网许可。
        stage = action.command
        # 卡片只展示相对脚本路径或程序文件名，内部快照仍保留真实路径与参数。
        if stage.script_root and stage.install:
            # 安装审核展示包名与选项，宿主生成的绝对环境路径仅保留在执行快照中。
            args = ("<技能独立环境>" if PureWindowsPath(arg).root else arg for arg in stage.argv)
            display = (PureWindowsPath(stage.program).name, *args)
        else:
            display = stage.argv if stage.script_root else (PureWindowsPath(stage.program).name, *stage.argv)
        name = list2cmdline(display)
        purpose = f"安装并检查 {target}，将修改本机环境。" if stage.install else ""
        # 同一个本机进程的网络能力无法独立开关，合并展示，但仍核对联网配置和禁网约束。
        return (SkillAccess(operation, name, purpose + "本机未隔离，可读写当前用户的文件并访问网络。"),)
    if rule.kind == "file":
        return (SkillAccess(operation, _file_target(target), "用于当前技能任务。"),)
    if rule.kind in {"network", "search"}:
        # API 的查询串属于请求内容，不能改变授权主机。其他类型仍要求固定端点。
        public_get = rule.kind == "network" and isinstance(action, SkillToolCall)
        url = urlsplit(target)
        if (url.scheme not in {"http", "https"} or not url.hostname or url.username is not None
                or (url.query and not public_get) or url.fragment or "\\" in target or re.search(r"[\s\x00-\x1f\x7f]", target)
                or not re.fullmatch(r"[a-zA-Z0-9.:\[\]-]+", url.netloc) or url.port == 0):
            raise ValueError("接口目标无效。")
        if rule.kind == "search":
            # 审核真实搜索的主机与参数类别，不能把普通 API 提议当作已接线工具。
            if not isinstance(action, SkillToolCall):
                raise ValueError("搜索必须通过宿主工具提出。")
            return (SkillAccess(operation, url.netloc.lower(), "发送本次搜索词和筛选条件"),)
        if public_get:
            # 真实 GET 不接受明文 HTTP 和自定义端口，卡片不展示查询参数值。
            if url.scheme != "https" or url.port not in (None, 443):
                raise ValueError("公开接口只支持标准 HTTPS。")
            return (SkillAccess(operation, url.hostname.lower(), "发送本次查询条件并读取 JSON"),)
        return (SkillAccess(operation, url.netloc.lower(), "发送本次任务的接口参数"),)
    if rule.kind in {"command", "script", "mcp"}:
        # 不显示命令行、环境变量或完整请求体。脚本路径在技能读取阶段已核对。
        if rule.kind != "script" and not re.fullmatch(r"[\w@.:-]+", target):
            raise ValueError("目标必须是单独的程序或工具名称。")
        name = f"{target} {action.subcommand}".strip()
        return (SkillAccess(operation, name, "仅审核本次调用，不包含联网或文件访问授权。"),)
    return ()


def _stop(message: str, *, blocked: bool = False) -> dict:
    """统一清理授权卡片，区分无法审核和已结束审核，禁止转入资料处理。"""
    logger.info("event=skill_review_end blocked=%s", blocked)
    return {"status": "interrupted" if blocked else "completed", "message": message,
            "waiting_question": None, "permission_scope": None, "question_kind": None,
            "skill_question_id": None}


class SkillReview:
    """每个工作流实例独立持有待答请求，检查点仅保留公开问题。"""

    def __init__(self, resolver: AccessResolver, operations: Mapping[str, SkillOperation]) -> None:
        """resolver 核对访问范围，operations 是与模型共享的操作清单。"""
        self._operations = operations
        self._file_labels = {name: rule.label for name, rule in operations.items() if rule.kind == "file"}
        self._resolve = resolver
        self._pending: OrderedDict[str, PendingSkillReview] = OrderedDict()

    def start(self, state: MaterialCollectionState,
              action: SkillNextAction | SkillToolCall) -> dict | SkillToolCall:
        """对已补齐参数的提议建立独立副本，先核对能力，再处理已有授权。"""
        rule = self._operations.get(action.operation)
        if not rule:
            return _stop("此操作未启用，未执行。", blocked=True)
        proposal = deepcopy(action)
        try:
            accesses = self._resolve(proposal, rule)
        except ValueError:
            if rule.kind == "network":
                # 不记录原始 URL，避免把查询内容或凭据写进日志。
                logger.warning("event=skill_api_target_rejected")
                return _stop("无法确认 API 地址。仅支持标准 HTTPS 地址，不能包含登录信息或片段。", blocked=True)
            return _stop("无法确认操作目标，请检查程序名或文件路径。", blocked=True)
        if not accesses:
            return _stop("无法确认访问范围，已停止，未执行。", blocked=True)
        return self._check(state, PendingSkillReview(proposal, accesses))

    def resume(self, state: MaterialCollectionState, answer: str) -> dict | SkillToolCall:
        """图已核对任务、问题编号和选项。消费原副本，拒绝或过期时不再推进。"""
        question = state["waiting_question"]
        review = self._pending.pop(question["question_id"], None)
        if answer == "不允许":
            return _stop("已拒绝本项操作，未执行后续步骤。")
        try:
            current = self._resolve(review.action, self._operations[review.action.operation]) if review else ()
        except ValueError:
            current = ()
        if not review or current != review.accesses:
            return _stop("审核已过期或访问目标已变化，请重新发起任务。", blocked=True)
        return self._check(state, replace(review, approved=review.approved | {state["permission_scope"]}))

    def _check(self, state: MaterialCollectionState, review: PendingSkillReview) -> dict | SkillToolCall:
        """每次恢复重查本轮权限，第一项未授权时立即暂停。拒绝优先于完全访问。"""
        # 先核对全部间接访问，再检查已授权限，防止完整访问放行已移除的操作。
        if any(item.operation not in self._operations for item in review.accesses):
            return _stop("该操作需要未启用的访问权限，未执行。", blocked=True)
        action = review.action
        stage = action.command if isinstance(action, SkillToolCall) else None
        if stage:
            network = self._operations.get(stage.network)
            if not network or network.kind != "network" or state["allow_web"] is False:
                return _stop("本机程序需要联网许可，当前禁止联网，未执行。", blocked=True)
        if state["allow_web"] is False and any(
                self._operations[item.operation].kind in {"network", "search"} for item in review.accesses):
            return _stop("当前任务禁止联网，未执行。", blocked=True)
        for item in review.accesses:
            rule = self._operations[item.operation]
            if rule.kind != "file":
                # 工具名是长期授权的唯一标识。目标、参数及批次序号只用于展示和本次执行。
                # 安装依赖会持久修改技能目录，运行脚本的授权不覆盖安装。
                installing = bool(stage and stage.install and stage.script_root)
                scope = "tool:install_dependencies" if installing else f"tool:{rule.name}"
                if installing:
                    question = f"允许为 {action.target} 联网安装本地依赖吗？{item.target}。本机未隔离，将写入本地技能依赖环境。"
                elif stage:
                    question = f"允许{rule.label} {item.target} 并联网吗？{item.purpose}"
                elif rule.kind == "search":
                    question = f"允许{rule.label}吗？将向 {item.target} {item.purpose}。批准后立即搜索并继续处理。"
                elif rule.kind == "network" and isinstance(action, SkillToolCall):
                    question = f"允许{rule.label} {item.target} 吗？将通过 HTTPS GET {item.purpose}。"
                elif rule.kind == "network":
                    question = f"允许{rule.label} 并联网访问 {item.target} 吗？将{item.purpose}。本阶段仅审核，不执行。"
                else:
                    question = f"允许{rule.label} {item.target} 吗？{item.purpose}当前不会执行。"
                if isinstance(action, SkillToolCall) and action.batch_id:
                    # 序号只用于区分连续卡片，不进入持久授权范围。
                    position = 1 + sum(result.batch_id == action.batch_id for result in action.activation.results)
                    total = position + len(action.remaining)
                    if total > 1:
                        question = f"本批第 {position}/{total} 项 · {question}"
                # 本机进程仍需明确授权该工具，浏览器的通用完全访问不自动启动进程。
                permissions = {**state["access_permissions"], "full_access": False} if stage else state["access_permissions"]
                waiting = request_access({**state, "access_permissions": permissions}, scope, question)
            else:
                try:
                    waiting = request_file_access(state, item.operation, _file_target(item.target),
                                                  labels=self._file_labels, purpose=item.purpose + "本阶段仅审核，不执行。")
                except ValueError:
                    return _stop("文件授权范围无效，未执行。", blocked=True)
            if waiting and waiting["permission_scope"] not in review.approved:
                waiting["waiting_question"]["reason"] = (
                    "始终允许后，此浏览器将允许所有技能安装依赖，脚本执行仍单独审核。"
                    if stage and stage.install and stage.script_root else
                    f"允许一次仅限当前请求。始终允许后，此浏览器内所有技能使用「{rule.label}」工具"
                    f"（{rule.name}）时都不再询问，包括不同目标和参数。")
                question_id = waiting["waiting_question"]["question_id"]
                self._pending[question_id] = review
                # 无人回答的旧卡片不无限占用内存，过期卡片恢复时安全停止。
                if len(self._pending) > 128:
                    self._pending.popitem(last=False)
                logger.info("event=skill_review_wait operation_kind=%s", item.operation)
                return {**waiting, "skill_question_id": None}
        # 只有真实工具请求返回给工作流执行；未接线的提议仍止于审核。
        if isinstance(review.action, SkillToolCall):
            logger.info("event=skill_review_approved operation_kind=%s", review.action.operation)
            return review.action
        return self._approved(review.action)

    @staticmethod
    def _approved(action: SkillNextAction) -> dict:
        """接收审核通过的原提议，只记录类别，严禁在此启动进程或访问外部资源。"""
        logger.info("event=skill_review_approved operation_kind=%s", action.operation)
        return _stop("权限审核已通过。当前阶段尚未执行操作。")
