"""将模型选择的可编辑对象及样式操作应用于成品副本。"""
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.util import Inches, Pt


def _objects(shapes, grouped=False):
    for shape in shapes:
        yield shape, grouped
        if hasattr(shape, "shapes"):
            yield from _objects(shape.shapes, True)


def edit_presentation(source, destination, edits):
    deck = Presentation(source)
    for edit in edits:
        if edit.page > len(deck.slides):
            raise ValueError("页码越界")
        slide = deck.slides[edit.page-1]
        values = edit.model_dump(exclude_none=True, exclude={"shape_id","page"})
        if not values:
            raise ValueError("没有具体修改")
        if edit.shape_id is None:
            if set(values) != {"color"}:
                raise ValueError("背景需要指定纯色")
            slide.background.fill.solid()
            slide.background.fill.fore_color.rgb = RGBColor.from_string(edit.color[1:])
            continue
        objects = {s.shape_id:(s,g) for s,g in _objects(slide.shapes)}
        if edit.shape_id not in objects:
            raise ValueError("对象不存在")
        shape, grouped = objects[edit.shape_id]
        geometry = {"x":"left","y":"top","width":"width","height":"height"}
        if geometry.keys() & values.keys():
            if grouped:
                raise ValueError("组合子对象位置使用局部坐标，请选择外层组合")
            for key, attr in geometry.items():
                if key in values:
                    setattr(shape, attr, Inches(values[key]))
            if shape.left + shape.width > deck.slide_width or shape.top + shape.height > deck.slide_height:
                raise ValueError("移动后的对象超出页面")
        if values.keys() - geometry.keys():
            if not shape.has_text_frame:
                raise ValueError("对象没有可编辑文字")
            if edit.text is not None:
                from integrations.presentations.presentation_text_writer import replace_slide_text
                from models.presentations.build_presentation_contract import TextReplacement
                replace_slide_text(slide,[TextReplacement(shape_id=edit.shape_id,text=edit.text)])
            for paragraph in shape.text_frame.paragraphs:
                for font in [paragraph.font, *(r.font for r in paragraph.runs)]:
                    if edit.color:
                        font.color.rgb = RGBColor.from_string(edit.color[1:])
                    if edit.font:
                        font.name = edit.font
                    if edit.size:
                        font.size = Pt(edit.size)
    deck.save(destination)
