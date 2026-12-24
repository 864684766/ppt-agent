"""根据状态选择工作流的下一个节点，不执行模型或网络请求。"""

from typing import Literal
from langgraph.graph import END
from models.web.research_contract import ResearchState


# 聊天首轮采用“概览优先”策略。两个独立正文来源通常足以形成第一版概览，
# 后续由用户追问时再补查，避免为了凑到默认的 5 个来源而继续消耗网络和模型调用。
# 这不是网页读取的安全上限，max_pages 仍然负责限制最坏情况下的总读取次数。
OVERVIEW_SOURCE_LIMIT = 2


def _next(state: ResearchState) -> Literal["query", "review", "fetch", "finalize"]:
    """检查候选后按优先级选择下一节点；从上往下，第一个满足的条件生效。

    返回值是已注册的节点名称；LangGraph会根据它运行对应节点。
    read_index是下一条待读候选的下标，也表示已经尝试读取的候选数。
    """
    # 检查候选时模型超时：保留未检查候选并进入finalize报告中断。
    if state["review_timeout_candidates"]:
        return "finalize"
    # 本轮还有尚未检查的候选批次：返回review继续逐批检查。
    if state["review_batches"]:
        return "review"
    # 已尝试读取的网页数达到上限（失败也计数）：进入finalize。
    if state["read_index"] >= state["max_pages"]:
        return "finalize"
    # 正式候选池中还有未读取的网页，且未达到读取上限：进入fetch读取下一条。
    if state["read_index"] < len(state["accepted"]) and state["read_index"] < state["max_pages"]:
        return "fetch"
    # 已无待读候选，但搜索轮数还没用完：进入query生成下一轮搜索。
    if state["attempt"] < state["max_attempts"]:
        return "query"
    # 无待读候选且搜索次数已用完：进入finalize生成结果和报告。
    return "finalize"


def _after_fetch(state: ResearchState) -> Literal["query", "fetch", "summarize", "finalize"]:
    """仅有新要点时汇总；空要点、读取失败后继续处理其他候选。

    state 是当前图状态，字段来自前面已完成的节点。返回值由调用方用于路由或合并到状态，不修改输入。
    """
    # 网页处理发生不可继续的故障时立即结束，保留已取得的部分结果。
    if state["workflow_error_kind"]:
        return "finalize"
    if state["provided_urls_only"]:
        # 用户指定的栏目先读取已选文章，避免每读一篇都重复汇总；上限内按队列顺序处理。
        if state["read_index"] < len(state["accepted"]) and state["read_index"] < state["max_pages"]:
            return "fetch"
        if state["defer_user_question"]:
            # 指定网页交由上层统一汇总时，本图读取完即可结束。
            return "finalize"
        # 最后一页即使失败或没有要点，前面已经提炼的内容仍需汇总。
        if any(item["points"] for item in state["page_extractions"]):
            return "summarize"
        # 指定网页均无可用要点时直接结束，由报告解释读取结果。
        return "finalize"
    if state["defer_user_question"]:
        # 聊天工作流将在上层统一汇总。首轮先收集少量独立正文来源形成概览，
        # 不再为了达到较大的 target_count 强制继续搜索。后续追问由上层重新规划。
        source_ids = {item["candidate_id"] for item in state["page_extractions"] if item["points"]}
        if len(source_ids) >= min(state["target_count"], OVERVIEW_SOURCE_LIMIT):
            return "finalize"
    elif state["needs_summary"]:
        # 独立网页研究仍由模型评估内容是否充分，反馈可用于下一轮搜索。
        return "summarize"
    # 未达到收集条件且仍有候选时，优先读取已有候选。
    if state["read_index"] < len(state["accepted"]) and state["read_index"] < state["max_pages"]:
        return "fetch"
    # 无待读候选：仍可搜索且仍可读取时回query，否则进入finalize。
    return "query" if not state["provided_urls_only"] and state["attempt"] < state["max_attempts"] and state["read_index"] < state["max_pages"] else "finalize"


def _after_summary(state: ResearchState) -> Literal["query", "fetch", "finalize"]:
    """有效来源数、缺口和内容问题共同决定是否停止；上限用尽时交给调用方。

    state 是当前图状态，字段来自前面已完成的节点。返回值由调用方用于路由或合并到状态，不修改输入。
    """
    # 汇总模型输出超限：进入finalize报告中断，不能当作资料不足。
    if state["summary_length_exceeded"]:
        return "finalize"
    # 有效来源达到目标，且汇总没有缺口和问题：进入finalize。
    summary = state["summary"]
    if (summary is not None and state["effective_count"] >= state["target_count"] and not summary["gaps"] and not summary["issues"]
            and (not state["provided_urls_only"] or state["read_index"] >= len(state["accepted"]))):
        return "finalize"
    # 资料尚不足，但网页读取次数已经用完：进入finalize。
    if state["read_index"] >= state["max_pages"]:
        return "finalize"
    # 已有尚未读取的正式候选：优先进入fetch读取，不立即重新搜索。
    if state["read_index"] < len(state["accepted"]):
        return "fetch"
    # 没有待读候选：搜索轮数未用完就回query，否则进入finalize。
    return "query" if not state["provided_urls_only"] and state["attempt"] < state["max_attempts"] else "finalize"


def _after_finalize(state: ResearchState) -> str:
    """仅资料不足时暂停；模型故障与正常完成均直接结束。

    state 是当前图状态，字段来自前面已完成的节点。返回值由调用方用于路由或合并到状态，不修改输入。
    """
    # finalize 已生成问题才进入询问节点，其他状态不等待用户。
    return "ask" if state["waiting_question"] is not None else END

