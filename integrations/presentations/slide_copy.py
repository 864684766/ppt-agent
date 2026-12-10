"""把确认大纲转换为放映文案。每页原始长文另存于对应幻灯片的演讲者备注。"""
import re
from models.outlines.presentation_outline import OutlineSlide


def bookend_pages(outline):
    """复制 outline 的页面列表，缺少封面或结尾时补充，返回新的页面列表。"""
    pages = list(outline.slides)
    if not any(p.role == "cover" for p in pages):
        pages.insert(0, OutlineSlide(role="cover", title=outline.title, bullets=[]))
    if not any(p.role == "closing" for p in pages):
        pages.append(OutlineSlide(role="closing", title="谢谢聆听", bullets=[]))
    return pages


def extract_highlights(page):
    """从大纲页面 page 提取放映短句并返回列表，不修改原要点。

    短要点直接展示；要点较多时选取代表项，长文尽量沿分句边界截取。
    """
    items = page.bullets
    substantive = [b for b in items if not re.match(r"(文章将全书|该文为|本段收录|该页仅提及)", b.content)]
    if substantive:
        items = substantive
    if len(items) > 4:
        items = [items[round(i*(len(items)-1)/3)] for i in range(4)]
    highlights = []
    for item in items:
        text = " ".join(item.content.split())
        if len(text) > 48:
            # 回目和括注完整保存在备注里，节选时避免把引文或括注截成半句。
            clean = re.sub(r"（[^（）]*）", "", text)
            parts = re.split(r"(?<=[。！？；，、;!?,])\s*", clean)
            excerpt = ""
            for part in parts:
                if len(excerpt + part) > 38:
                    break
                excerpt += part
            text = excerpt.rstrip("、；，;,: ") or clean[:37] + "…"
        highlights.append(text)
    return highlights
