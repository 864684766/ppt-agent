"""制作与反馈共用的模板对象摘要。"""

def shape_rows(shapes):
    for shape in shapes:
        yield shape
        yield from shape_rows(shape["children"])


def describe(slides):
    """只传模型识别对象所需的简短标签和实际编号，几何单位为英寸。"""
    return [[{"id": s["shape_id"], "name": s["name"], "type": s["shape_type"],
              "text": (s["text"] or "")[:80], "space": s["coordinate_space"],
              "box": [round((s[k] or 0)/914400, 2) for k in ("left_emu","top_emu","width_emu","height_emu")]}
             for s in shape_rows(page["shapes"])] for page in slides]
