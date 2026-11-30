"""沿用模板的字体与配色，按文本框容量统一标题和正文的字号。"""
import unicodedata

from lxml import etree

from integrations.presentations.ppt_master_svg_edits import SVG


def polish_slide_text(path, *, bookend):
    """只改幻灯片自身的简单文字框，保留母版、复杂对象及多段落的层级。"""
    tree = etree.parse(path, etree.XMLParser(resolve_entities=False, no_network=True))
    root = tree.getroot()
    boxes = []
    for group in root:
        if not group.get("data-pptx-source-ref", "").startswith("slide:"):
            continue
        frame = group.get("data-pptx-frame")
        nodes = group.findall(SVG + "text")
        if frame and len(nodes) == 1:
            node = nodes[0]
            if node.get("data-pptx-text-model") or not "".join(node.itertext()).strip():
                continue
            boxes.append((node, list(map(float, frame.split()))))
    if not boxes:
        return 0

    # 原模板字号最大者作为主标题，按每个文字框的起点、锚点和剩余宽度限制字号。
    title, _ = max(boxes, key=lambda pair: float(pair[0].get("font-size", "16")))
    updated = 0
    for node, (x, y, w, h) in boxes:
        text = "".join(node.itertext())
        units = sum(1 if unicodedata.east_asian_width(c) in ("W", "F") else .64 for c in text)
        start = float(node.get("x", x))
        anchor = node.get("text-anchor", "start")
        room = {"middle": 2 * min(start-x, x+w-start), "end": start-x}.get(anchor, x+w-start)
        preferred = (40 if bookend else 34) if node is title else 24
        size = min(preferred, (room-4) / max(1, units*1.14), h*.78)
        if size < 8:
            continue
        updated += 1
        for run in node.iter():
            if run is node or "font-size" in run.attrib:
                run.set("font-size", f"{size:.2f}")
        if node is title:
            node.set("font-weight", "bold")
        node.set("y", f"{y+h*.5+size*.32:.2f}")
    tree.write(path, encoding="utf-8")
    return updated
