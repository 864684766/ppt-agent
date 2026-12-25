"""根据状态选择工作流的下一个节点，不执行模型或网络请求。"""

from langgraph.graph import END
from models.materials.material_collection_state import MaterialCollectionState


def _route_analysis(state: MaterialCollectionState) -> str:
    """先处理失败和澄清，再根据本轮资料计划选择下一节点。

    state 是当前图状态，字段来自前面已完成的节点。返回值由调用方用于路由或合并到状态，不修改输入。
    """
    # 直接答复已经完成，分析失败也在此结束。
    if state["status"] in {"interrupted", "completed"}:
        return END
    # 缺少必需信息时先暂停询问，不能执行资料分支。
    if state["waiting_question"]:
        return "ask"
    analysis = state["analysis"]
    # 没有计划属于内部状态错误，不把它当作任何一种资料来源。
    if not analysis or not analysis.get("plan"):
        raise ValueError("需求分析未生成可执行计划。")
    plan = analysis["plan"]
    # 技能编号独立于资料来源：先读技能，再按来源计划读取网页、文件或汇总。
    if plan.get("skill_id"):
        return "skill"
    # 已有资料可满足要求时，跳过新的网页和文件读取，直接整理。
    if plan["source_mode"] == "existing":
        return "summarize"
    # 仅使用网页时进入网页子图，由它搜索和读取正文。
    if plan["source_mode"] == "web":
        return "web"
    # 仅文件和“先文件后网页”都先进入文件分支；文件完成后再判断下一步。
    if plan["source_mode"] == "file" or plan["execution_order"] == "file_then_web":
        return "file"
    # 其余有效计划为文件与网页相互独立，可并发处理后合并。
    return "parallel"


def _route_after_file(state: MaterialCollectionState) -> str:
    """仅文件直接汇总；先文件后网页必须在文件成功后才搜索。

    state 是当前图状态，字段来自前面已完成的节点。返回值由调用方用于路由或合并到状态，不修改输入。
    """
    file = state["file"]
    # 文件失败或中断时不以不完整内容驱动搜索；交给汇总节点保留结果及失败状态。
    if state["status"] == "interrupted" or not file or file["status"] != "completed":
        return "summarize"
    analysis = state["analysis"]
    # 文件已完成但缺少计划是内部状态错误，不能猜测是否应该联网。
    if not analysis or not analysis.get("plan"):
        raise ValueError("需求分析未生成可执行计划。")
    # 搜索依赖文件内容时，在文件成功后继续网页分支。
    if analysis["plan"]["execution_order"] == "file_then_web":
        return "web"
    # 仅文件计划已取得文件结果，可以进入汇总。
    return "summarize"


def _route_after_skill(state: MaterialCollectionState) -> str:
    """技能处理失败则停止；成功后按是否已有大纲决定是否汇总。

    state 是当前图状态，字段来自前面已完成的节点。返回值由调用方用于路由或合并到状态，不修改输入。
    """
    if state["status"] == "awaiting_user":
        return "ask"
    if state["status"] == "running" and state.get("skill_session"):
        # 每完成一项操作写一次检查点，下一步仍须独立核对授权。
        return "skill"
    # 技能读取或处理失败时保留中断状态，不继续生成结果。
    if state["status"] == "interrupted":
        return END
    plan = state["analysis"]["plan"]
    # 技能提供指导，资料需求仍按原计划执行。
    if plan["source_mode"] == "web":
        return "web"
    if plan["source_mode"] == "file" or plan["execution_order"] == "file_then_web":
        return "file"
    if plan["source_mode"] == "both":
        return "parallel"
    # 技能首稿可能已经生成大纲；否则技能要点还需进入汇总。
    return "finalize" if state["outline"] else "summarize"


def _route_finalized(state: MaterialCollectionState) -> str:
    """资料不足时询问；充分或中断则结束。

    state 是当前图状态，字段来自前面已完成的节点。返回值由调用方用于路由或合并到状态，不修改输入。
    """
    # finalize 已创建待回答问题时进入 ask；否则无需用户选择，直接结束本轮。
    if state["waiting_question"]:
        return "ask"
    return END


def _route_answer(state: MaterialCollectionState) -> str:
    """澄清后重新分析；选择使用现有资料后重新汇总并生成大纲。

    state 是当前图状态，字段来自前面已完成的节点。返回值由调用方用于路由或合并到状态，不修改输入。
    """
    # running 表示用户选择继续：使用现有资料则汇总，否则用补充内容重新分析。
    if state["status"] == "running":
        if state.get("skill_session"):
            return "skill"
        return "summarize" if state["use_current"] else "analyze"
    # 等待外部补充资料或用户结束任务时，本轮图不再执行其他节点。
    return END

