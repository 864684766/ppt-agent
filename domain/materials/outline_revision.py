"""把本轮生成的页面合入同一主题的历史快照，供下一次追问定位页面。"""


from models.materials.material_summary import MaterialMergedPoint, MaterialSummary
from models.outlines.presentation_outline import OutlineSlide, PresentationOutline


def apply_page_scope(summary: MaterialSummary, state: dict) -> MaterialSummary:
    """按 state 中的操作限制本轮页数，返回保留引用的 summary，首稿和显式多页沿用原编排。"""
    outline = summary.outline
    plan = (state.get("analysis") or {}).get("plan") or {}
    if not state.get("prior_outline") or plan.get("outline_action") == "append_many" or not outline or len(outline.slides) <= 1:
        return summary
    # 模型偶尔会把一个专题拆成多页。合并相同文字的引用，保留不同事实，不沿用局部图表。
    grouped: dict[str, list[str]] = {}
    for slide in outline.slides:
        for bullet in slide.bullets:
            grouped.setdefault(bullet.content, []).extend(bullet.point_ids)
    points = [MaterialMergedPoint(content=text, point_ids=list(dict.fromkeys(ids))) for text, ids in grouped.items()]
    page = OutlineSlide.model_validate({"role": "content", "title": outline.title,
                                       "bullets": [point.model_dump() for point in points]})
    return MaterialSummary(points=points, issues=summary.issues,
                           outline=PresentationOutline(title=outline.title, slides=[page]))


def _page_signature(page: dict) -> tuple[str, tuple[str, ...]]:
    """读取 page 的标题和有序正文，返回与前端一致的重复页判断依据。"""
    return page["title"].strip(), tuple(item["content"].strip() for item in page["bullets"])


def outline_snapshot(previous: dict) -> dict | None:
    """previous 是上一轮检查点。返回独立组合的大纲，失败或未生成时沿用旧版。

    接口只交付本轮生成的页。这里不修改检查点中的列表，允许多个追问从同一轮分支。
    """
    base = previous.get("prior_outline")
    incoming = previous.get("outline")
    if not base:
        return incoming
    if not incoming or previous.get("status") != "completed":
        return base
    plan = (previous.get("analysis") or {}).get("plan") or {}
    slides = list(base["slides"])
    additions = incoming["slides"]
    if plan.get("target_title"):
        # 工作流已核对过唯一标题。修改页时不让生成结果覆盖其他页面。
        index = next(i for i, page in enumerate(slides) if page["title"] == plan["target_title"])
        original = slides[index]
        if plan["outline_action"] == "extend":
            bullets = list(original["bullets"])
            seen = {item["content"].strip() for item in bullets}
            for page in additions:
                for item in page["bullets"]:
                    if item["content"].strip() not in seen:
                        bullets.append(item)
                        seen.add(item["content"].strip())
            slides[index] = {**original, "bullets": bullets, "visual": None}
        else:
            # 前端同样拒绝用多页覆盖单页。
            if len(additions) != 1:
                return base
            slides[index] = additions[0]
    else:
        # 新页放在结束页之前。同一来源能支持不同页面，不能按引用编号跨页删除。
        index = next((i for i, page in enumerate(slides) if page["role"] == "closing"), len(slides))
        seen_pages = {_page_signature(page) for page in slides}
        fresh = []
        for page in additions:
            signature = _page_signature(page)
            if signature not in seen_pages:
                fresh.append(page)
                seen_pages.add(signature)
        if len(slides) + len(fresh) > 50:
            return base
        slides[index:index] = fresh
    return {**base, "slides": slides}


def outline_instruction(state: dict) -> str:
    """从当前图状态 state 的已确认计划生成本轮任务说明，不让汇总模型重新选择操作。"""
    plan = (state.get("analysis") or {}).get("plan") or {}
    if plan.get("target_title"):
        page = next(item for item in state["prior_outline"]["slides"] if item["title"] == plan["target_title"])
        task = "只输出要补充的新要点" if plan["outline_action"] == "extend" else "输出修改后完整的一页"
        return f"{task}。原页为{page['title']}，原有要点为" + "、".join(b["content"] for b in page["bullets"])
    if state.get("prior_outline"):
        if plan.get("outline_action") == "append_many":
            return "只编排本轮要求新增的多页内容，旧页由程序保留。"
        return "只生成一张专题页，sections 仅一项。精选直接回答本轮问题的核心事实，省略周边建议。旧页由程序保留。"
    return "根据本轮要求生成大纲。"
