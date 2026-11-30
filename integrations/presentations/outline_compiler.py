"""把检查工具的模板事实、大纲及模型选择转换成已校验的构建工具参数。"""
from pptx.enum.text import MSO_AUTO_SIZE
from pptx import Presentation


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


def page_plans(pages, structure, references, highlights):
    """清除模板示例文字，使用水平标题框和逐条正文框，避免继承竖排或旋转。"""
    width, height = (structure[k]/914400 for k in ("slide_width_emu", "slide_height_emu"))
    plans = []
    for page, number, lines in zip(pages, references, highlights, strict=True):
        shapes = shape_rows(structure["slides"][number-1]["shapes"])
        replacements = [{"shape_id":s["shape_id"], "text":""} for s in shapes if (s["text"] or "").strip()]
        def textbox(text, y, h, size):
            return dict(type="text", x=width*.105, y=height*y, width=width*.79, height=height*h,
                        text=text, font_size=size, color="#202C39")
        banner = page.role != "content" and not lines
        elements = [textbox(page.title, .37 if banner else .12, .24 if banner else .16, 36 if banner else 29)]
        for i, line in enumerate(lines):
            elements.append(textbox(line, .32+i*.146, .13, 19))
        plans.append(dict(role=page.role,source_slide_number=number,replacements=replacements,elements=elements))
    return plans


def finish_outline(path, title, pages, highlights):
    """在新增文字下方放置留白底板；保留模板外缘，同时隔开中央装饰与正文。"""
    from pptx.dml.color import RGBColor
    from pptx.enum.shapes import MSO_SHAPE
    from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
    from pptx.util import Pt
    deck = Presentation(path)
    deck.core_properties.title = title
    w, h = deck.slide_width, deck.slide_height
    for page, lines, slide in zip(pages, highlights, deck.slides, strict=True):
        frames = list(slide.shapes)[-(1 + len(lines)):]
        banner = page.role != "content" and not lines
        panel = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, int(w*.065), int(h*(.32 if banner else .08)),
                                       int(w*.87), int(h*(.35 if banner else .84)))
        panel.adjustments[0] = .035
        panel.fill.solid()
        panel.fill.fore_color.rgb = RGBColor.from_string("FFFFFF")
        panel.line.fill.background()
        panel.name = "文字阅读区"
        frames[0]._element.addprevious(panel._element)
        for i, (shape, text) in enumerate(zip(frames, [page.title, *lines], strict=True)):
            if shape.text != text:
                raise ValueError("成品文字与放映文案不一致。")
            shape.name = "大纲标题" if i == 0 else f"大纲正文 {i}"
            frame = shape.text_frame
            frame.auto_size = MSO_AUTO_SIZE.TEXT_TO_FIT_SHAPE
            frame.vertical_anchor = MSO_ANCHOR.MIDDLE
            paragraph = frame.paragraphs[0]
            paragraph.font.bold = i == 0
            if banner:
                paragraph.alignment = PP_ALIGN.CENTER
            if i:
                paragraph.space_after = Pt(0)
                marker = slide.shapes.add_shape(MSO_SHAPE.OVAL, int(w*.092), int(shape.top + shape.height*.46),
                                                int(h*.012), int(h*.012))
                marker.fill.solid()
                marker.fill.fore_color.rgb = RGBColor.from_string("526676")
                marker.line.fill.background()
        if page.bullets:
            slide.notes_slide.notes_text_frame.text = "\n\n".join(b.content for b in page.bullets)
    deck.save(path)
