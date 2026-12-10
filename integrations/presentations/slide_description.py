"""制作与反馈共用的模板对象摘要。"""

def shape_rows(shapes):
    """依次产生 shapes 中的对象及组合内的子对象，保留原遍历顺序。

    这是生成器：调用本身不会生成列表，遍历时 yield 和 yield from 才逐项提供对象。
    """
    for shape in shapes:
        yield shape
        yield from shape_rows(shape["children"])


def describe(slides):
    """将 slides 结构转换为逐页对象摘要列表，供定位页面对象使用。

    摘要保留实际编号、短文本及坐标，几何值从 EMU 换算为英寸。
    """
    return [[{"id": s["shape_id"], "name": s["name"], "type": s["shape_type"],
              "text": (s["text"] or "")[:80], "space": s["coordinate_space"],
              "box": [round((s[k] or 0)/914400, 2) for k in ("left_emu","top_emu","width_emu","height_emu")]}
             for s in shape_rows(page["shapes"])] for page in slides]
