"""将放映文案填入参考页的实际文字框。"""
import math
from lxml import etree
from integrations.presentations.ppt_master_svg_edits import SVG


def fill_page(path, destination, title, lines):
    """将 title 和 lines 写入 path 参考页，并保存到 destination。

    优先沿用本页文字框的位置和颜色，空间不足时补充横排文字；解析或写入失败向上传播。
    """
    # 只解析文件本身，不加载 XML 外部实体；viewBox 用作页面坐标范围。
    tree = etree.parse(path, etree.XMLParser(resolve_entities=False, no_network=True))
    root = tree.getroot()
    _, _, width, height = map(float, root.get("viewBox").split())
    slots = []
    for node in list(root.iter(SVG + "text")):
        parent = next((p for p in node.iterancestors() if p.get("data-pptx-source-ref")), None)
        if parent is None or not parent.get("data-pptx-source-ref").startswith("slide:"):
            continue
        x, y, w, h = map(float, parent.get("data-pptx-frame", "0 0 0 0").split())
        if w >= width * .18 and h > 0:
            slots.append((parent, x, y, w, h, {key: node.get(key) for key in ("fill", "font-family", "font-weight", "font-style") if node.get(key)}))
        # 移除模板示例文案，同时保留原生图形及背景。
        node.getparent().remove(node)
    # 近似按从上到下、从左到右排列可用文字区域，供标题和正文依次选择。
    slots.sort(key=lambda slot: (round(slot[2] / 12), slot[1]))
    used = set()
    occupied = []
    for index, text in enumerate([title, *lines]):
        # 字体替代、粗体及全角标点会增加实际宽度；左右各留 4px。
        glyph_units = max(1, len(text)) * (1.22 if index == 0 else 1.16)
        available = [slot for slot in slots if slot[0] not in used and
                     (slot[3] - 8 >= glyph_units * (22 if index == 0 else 17) or
                      (index > 0 and slot[4] >= 52 and
                       math.ceil(glyph_units * 17 / max(1,slot[3]-8)) * 24 <= slot[4]))]
        # 模板中不同对象可能共享同一几何框，尤其是进入动画前后重叠的占位符。
        available = [slot for slot in available if not any(
            slot[1] < x+w and x < slot[1]+slot[3] and slot[2] < y+h and y < slot[2]+slot[4]
            for x, y, w, h in occupied)]
        rows = [text]
        if available:
            group, x, y, w, h, style = available[0]
            used.add(group)
            size = min(38 if index == 0 else 26, h * .75, (w - 8) / glyph_units)
            if index and size < 17 and h >= 52:
                size = 17
                per_line = max(1, int((w-8) / (size*1.16)))
                rows = [text[i:i+per_line] for i in range(0, len(text), per_line)]
        else:
            group, style = root, {"fill": "#203047"}
            x, w = width * .08, width * .84
            y, h = (height * .12, height * .16) if index == 0 else (height * (.29 + .145 * (index-1)), height * .125)
            group = etree.SubElement(root, SVG + "g", {"data-pptx-bounds": f"{x} {y} {w} {h}"})
            size = min(38 if index == 0 else 24, (w - 8) / glyph_units)
        occupied.append((x, y, w, h))
        baseline = y + h / 2 + size * .32 - (len(rows) - 1) * size * .7
        label = etree.SubElement(group, SVG + "text", x=str(round(x + 4, 2)),
                                 y=str(round(baseline, 2)), **style)
        label.set("font-size", str(round(size, 2)))
        if index == 0:
            label.set("font-weight", "bold")
        # ppt-master 将首行及具有相对行距的续行映射为同一个原生段落块。
        label.text = rows[0]
        for line in rows[1:]:
            span = etree.SubElement(label, SVG + "tspan", x=label.get("x"), dy=str(round(size * 1.4, 2)))
            span.text = line
    tree.write(destination, encoding="utf-8")
