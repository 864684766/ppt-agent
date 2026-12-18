"""根据本轮大纲和引用构造来源报告及结束状态。"""

from collections.abc import Set
from uuid import uuid4

from domain.web.provided_web_addresses import provided_web_candidates
from models.materials.material_collection_state import MaterialCollectionState


def _source_target(state: MaterialCollectionState) -> int:
    """只使用指定文件或网页时，以请求提供的资料数为目标。

    state 是当前图状态，字段来自前面已完成的节点。返回值由调用方用于路由或合并到状态，不修改输入。
    """
    analysis = state["analysis"] or {}
    plan = analysis.get("plan") or {}
    if plan.get("source_mode") in {"file", "existing"}:
        return 1
    if state["web"] and state["web"].get("provided_urls_only"):
        supplied = provided_web_candidates(state["question"])
        return max(1, len(supplied)) + int(plan.get("source_mode") == "both")
    return state["target_count"]


def _covers_requested_sources(state: MaterialCollectionState, sources: Set[tuple[str, str]]) -> bool:
    """明确指定的文件及网址应各有引用，补充链接不能替代指定资料。

    state 是当前图状态，字段来自前面已完成的节点；sources 是大纲引用的来源类型和编号集合。返回值由调用方用于路由或合并到状态，不修改输入。
    """
    plan = (state["analysis"] or {}).get("plan") or {}
    mode = plan.get("source_mode")
    if mode in {"file", "both"} and state["file_source_id"] and ("file", state["file_source_id"]) not in sources:
        return False
    if mode == "both" and not any(kind == "web" for kind, _ in sources):
        return False
    web = state["web"]
    if not web or not web.get("provided_urls_only"):
        return True
    requested = {item["url"] for item in provided_web_candidates(state["question"])}
    cited_urls = {url for page in web["pages"] if ("web", page["candidate_id"]) in sources
                  for url in (page["requested_url"], page["final_url"])}
    return requested <= cited_urls


def _finalize(state: MaterialCollectionState) -> dict:
    """先生成客观报告，再根据大纲和中断状态决定是否询问。

    state 是当前图状态，字段来自前面已完成的节点。返回值由调用方用于路由或合并到状态，不修改输入。
    """
    report = _build_report(state)
    if state["outline"]:
        return _finalize_outline(state, report)
    if state["status"] == "interrupted":
        return {"report": report, "waiting_question": None}
    return _question_for_missing_outline(state, report)


def _build_report(state: MaterialCollectionState) -> dict:
    """合并文件、网页及来源覆盖问题；来源数由实际引用计算。

    state 是当前图状态，字段来自前面已完成的节点。返回值由调用方用于路由或合并到状态，不修改输入。
    """
    summary = state["summary"]
    referenced = {p for item in (summary or {}).get("points", []) for p in item["point_ids"]}
    sources = {(ref["kind"], ref["source_id"]) for item in state["summary_inputs"]
               if item["point_id"] in referenced for ref in item["references"]}
    issues = list((summary or {}).get("issues", []))
    target = _source_target(state)
    web = state["web"]
    file = state["file"]
    web_report = web.get("report") if web else None
    if web_report:
        issues.extend({"type": "content_gap", "message": issue["message"], "point_ids": []}
                      for issue in web_report["issues"]
                      if issue["type"] in {"followup_unread", "webpage_read_failed", "search_failed",
                                          "search_partially_failed", "workflow_failed", "review_timeout", "review_unfinished"})
    if file and file.get("report") and file["status"] != "completed":
        issues.append({"type": "content_gap", "message": file["report"]["message"], "point_ids": []})
    if state["status"] == "interrupted" and state["outline"]:
        issues.append({"type": "content_gap", "message": state["message"], "point_ids": []})
    if state["outline"] and not _covers_requested_sources(state, sources):
        issues.append({"type": "source_requirement", "message": "本版大纲尚未覆盖全部指定资料。", "point_ids": []})
    return {"web": web["report"] if web else None,
            "file": file["report"] if file else None,
            "source_count": len(sources) if state["outline"] or state["status"] != "interrupted" else None,
            "target_source_count": target, "issues": issues}


def _finalize_outline(state: MaterialCollectionState, report: dict) -> dict:
    """区分正常大纲、模型回退草稿和未完成的行动计划。

    state 是当前图状态，字段来自前面已完成的节点；report 是根据本轮资料生成的检查报告。返回值由调用方用于路由或合并到状态，不修改输入。
    """
    outline_error = state["outline_error"]
    if outline_error:
        reason = {"model_timeout": "超时", "model_connection": "连接失败",
                  "output_too_long": "输出超限"}.get(outline_error, "失败")
        return {"status": "interrupted", "message": f"模型整理{reason}，已按提炼顺序生成带来源的草稿。",
                "report": report, "waiting_question": None}
    # 生成成功时统一提示完成；来源问题保留在 report 中。
    return {"status": "completed", "message": "大纲已生成。", "report": report, "waiting_question": None}


def _question_for_missing_outline(state: MaterialCollectionState, report: dict) -> dict:
    """没有大纲且未中断时，构造可继续补充资料的问题。

    state 是当前图状态，字段来自前面已完成的节点；report 是根据本轮资料生成的检查报告。返回值由调用方用于路由或合并到状态，不修改输入。
    """
    summary = state["summary"]
    issues = report["issues"]
    options = ["provide_materials"]
    if summary and summary["points"]:
        options.append("use_current")
    options.append("end_conversation")
    details = ["本轮没有形成可用大纲。"]
    details.extend(item["message"] for item in issues[:3])
    question = {"question_id": uuid4().hex, "question": "本轮暂无可用大纲，可以继续补充资料。",
                "reason": " ".join(details)[:1000],
                "options": options, "allow_free_text": False}
    return {"status": "awaiting_user", "message": "本轮暂无可用大纲，可在下一轮补充资料。", "report": report, "question_kind": "materials", "outline": None,
            "waiting_question": question}

