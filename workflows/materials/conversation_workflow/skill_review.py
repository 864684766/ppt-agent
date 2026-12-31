"""技能提议的权限审核。只消费原请求，不执行模型提供的命令。"""

from collections import OrderedDict
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
import json
import logging
from ntpath import isreserved
from pathlib import PureWindowsPath
import re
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
    if rule.kind == "file":
        return (SkillAccess(operation, _file_target(target), "用于当前技能任务。"),)
    if rule.kind in {"network", "search"}:
        # 仅公开主机和端口，拒绝凭据、混入的参数和歧义地址。
        url = urlsplit(target)
        if (url.scheme not in {"http", "https"} or not url.hostname or url.username is not None
                or url.query or url.fragment or "\\" in target or re.search(r"[\s\x00-\x1f\x7f]", target)
                or not re.fullmatch(r"[a-zA-Z0-9.:\[\]-]+", url.netloc) or url.port == 0):
            raise ValueError("接口目标无效。")
        if rule.kind == "search":
            # 审核真实搜索的主机与参数类别，不能把普通 API 提议当作已接线工具。
            if not isinstance(action, SkillToolCall):
                raise ValueError("搜索必须通过宿主工具提出。")
            return (SkillAccess(operation, url.netloc.lower(), "发送本次搜索词和筛选条件"),)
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

    def start(self, state: MaterialCollectionState, skill_id: str,
              action: SkillNextAction | SkillToolCall) -> dict | SkillToolCall:
        """对已补齐参数的提议建立独立副本，先核对能力，再处理已有授权。"""
        rule = self._operations.get(action.operation)
        if not rule:
            return _stop("此操作未启用，未执行。", blocked=True)
        proposal = deepcopy(action)
        try:
            accesses = self._resolve(proposal, rule)
        except ValueError:
            return _stop("无法确认操作目标，请检查接口地址、程序名或文件路径。", blocked=True)
        if not accesses:
            return _stop("无法确认访问范围，已停止，未执行。", blocked=True)
        return self._check(state, PendingSkillReview(skill_id, proposal, accesses))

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
        if state["allow_web"] is False and any(
                self._operations[item.operation].kind in {"network", "search"} for item in review.accesses):
            return _stop("当前任务禁止联网，未执行。", blocked=True)
        for item in review.accesses:
            rule = self._operations[item.operation]
            if rule.kind != "file":
                # 对原始操作与参数生成精确范围，切换目标、子命令或参数都要重新审核。
                action = review.action
                identity = json.dumps([review.skill_id, action.operation, action.target, action.arguments,
                                       item.operation, item.target, item.purpose], ensure_ascii=False).encode()
                scope = f"{rule.kind}:skill:{sha256(identity).hexdigest()}"
                if rule.kind == "search":
                    question = f"允许{rule.label}吗？将向 {item.target} {item.purpose}。批准后立即搜索并继续处理。"
                elif rule.kind == "network":
                    question = f"允许{rule.label} 并联网访问 {item.target} 吗？将{item.purpose}。本阶段仅审核，不执行。"
                else:
                    question = f"允许{rule.label} {item.target} 吗？{item.purpose}当前不会执行。"
                waiting = request_access(state, scope, question)
            else:
                try:
                    waiting = request_file_access(state, item.operation, _file_target(item.target),
                                                  labels=self._file_labels, purpose=item.purpose + "本阶段仅审核，不执行。")
                except ValueError:
                    return _stop("文件授权范围无效，未执行。", blocked=True)
            if waiting and waiting["permission_scope"] not in review.approved:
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
