"""对资料收集结果应用用户决定，不依赖图或HTTP。"""

from typing import cast

from models.web.research_contract import ResearchState


def apply_research_decision(state: ResearchState, decision: str) -> ResearchState:
    """处理调用方的选择，返回新状态；不实现前端交互或会话恢复。"""
    if state["status"] != "awaiting_user" or decision not in state["user_options"]:
        raise ValueError("当前状态或用户选择无效。")
    result = dict(state)
    result["user_options"] = []
    if decision == "provide_materials":
        result["status"] = "needs_materials"
        result["message"] = "请提供参考资料，收到并解析后再继续。"
    elif decision == "use_current":
        result["status"] = "completed"
        result["message"] = "用户选择使用当前资料；最终PPT可能少于8至12页，内容和来源仍需核对。"
    else:
        result["status"] = "cancelled"
        result["message"] = "当前信息不足，本次对话结束；可以换一个主题试试。"
    return cast(ResearchState, result)
