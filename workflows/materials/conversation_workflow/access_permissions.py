"""按实际访问范围决定是否暂停。读取内置技能文本无需申请。"""

from uuid import uuid4

from models.materials.material_collection_state import MaterialCollectionState

WEB_SCOPE = "network:web-research"
OPTIONS = ["允许一次", "始终允许", "不允许"]


def request_access(state: MaterialCollectionState, scope: str, question: str) -> dict | None:
    """检查当前请求权限和已核对的单次回答。已授权返回 None，否则生成待暂停的问题。"""
    permissions = state["access_permissions"]
    # 仅恢复原问题后才会携带同一范围回到操作节点，不能沿用到其他操作。
    if permissions.get("full_access") or scope in permissions.get("scopes", []) or (
        state["status"] == "running" and state["permission_scope"] == scope
    ):
        return None
    return {"question_kind": None, "status": "awaiting_user", "permission_scope": scope,
            "message": "需要你的授权才能继续。",
            "waiting_question": {"question_id": uuid4().hex, "question": question,
                                 "reason": "允许一次仅限本轮该操作。始终允许会在本浏览器记住同一范围，适用于后续任务。",
                                 "options": OPTIONS, "allow_free_text": False}}


# 权限按文件动作隔离，同一目标的读取、新建、修改和删除互不授权。
_FILE_ACTIONS = {"read": "读取", "create": "新建", "modify": "修改", "delete": "删除"}


def request_file_access(state: MaterialCollectionState, operation: str, target: str, *, purpose: str) -> dict | None:
    """按当前权限、文件操作及宿主校验过的目标申请许可，purpose 说明用途。

    target 是具体文件或以斜杠结尾的新建目录范围。未知操作、空目标或越界标识直接拒绝。
    这里只判断权限，不开放文件能力，实际路径和链接仍由执行器核对。
    """
    if operation not in _FILE_ACTIONS or not target.strip() or ".." in target.split("/"):
        raise ValueError("文件操作或目标无效。")
    scope = f"file:{operation}:{target}"
    if len(scope) > 1024:
        raise ValueError("文件授权范围过长。")
    # 目录授权仅表示在指定目录新建文件，不能用于读、改、删目录中的文件。
    if target.endswith("/"):
        if operation != "create":
            raise ValueError("请指定要操作的文件。")
        action = f"在 {target} 中新建文件"
    else:
        action = f"{_FILE_ACTIONS[operation]}文件 {target}"
    return request_access(state, scope, f"允许{action}吗？{purpose}")


def check_web_access(state: MaterialCollectionState) -> dict:
    """网页或并行节点启动前检查整轮检索权限。明确禁网优先，放行即消费单次授权。"""
    if state["allow_web"] is False:
        return {"status": "interrupted", "message": "当前任务禁止联网。", "permission_scope": None}
    # 调用方显式允许本轮联网时，无需再次询问。
    if state["allow_web"] is True:
        return {"permission_scope": None}
    plan = state["analysis"]["plan"]
    # 依赖文件时，搜索词还可能包含从用户文件提炼的信息。
    context = "搜索词可能包含附件要点。" if plan["execution_order"] == "file_then_web" else ""
    return request_access(state, WEB_SCOPE, "允许本轮联网搜索和读取网页吗？搜索词会发送给搜索服务，"
                          "也可能直接访问你提供的网址。" + context) or {"permission_scope": None}


def permission_answer(state: MaterialCollectionState, answer: str) -> dict:
    """接收已核对编号的选项。拒绝时终止，批准时保留范围供对应节点消费。"""
    if not state["permission_scope"] or answer not in OPTIONS:
        raise ValueError("授权请求无效。")
    clear = {"waiting_question": None, "question_kind": None}
    if answer == "不允许":
        return {**clear, "status": "completed", "message": "已拒绝本项操作，未执行后续步骤。",
                "permission_scope": None}
    return {**clear, "status": "running", "message": "已授权，继续处理。"}
