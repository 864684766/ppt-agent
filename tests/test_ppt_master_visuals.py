"""用技能导出的真实文件核对列表段落、原生表格与图表。"""
from pathlib import Path
from zipfile import ZipFile
from typing import get_args
from models.presentations.slide_visual import VisualKind
import pytest
from pptx import Presentation
from integrations.presentations.ppt_master_renderer import PptMasterRenderer
from models.outlines.presentation_outline import OutlineSlide

@pytest.mark.asyncio
async def test_master_visuals(tmp_path):
    root = Path(__file__).resolve().parents[1]
    renderer = PptMasterRenderer(root/"skills")
    source = tmp_path/"source.pptx"
    deck = Presentation()
    deck.slides.add_slide(deck.slide_layouts[6])
    deck.save(source)
    pages=[]
    for kind in get_args(VisualKind):
        data={"categories":["A","B"],"series":[{"name":"Y","values":[1,2]}]}
        if kind in ("list","numbered"):
            data={"items":["第一项","第二项"]}
        if kind=="table":
            data={"columns":["季度","金额"],"rows":[["Q1","100"],["Q2","200"]]}
        if kind=="scatter":
            data={"series":[{"name":"Y","x":[1,2],"y":[3,4]}]}
        if kind=="bubble":
            data={"series":[{"name":"Y","x":[1,2],"y":[2,3],"size":[4,5]}]}
        if kind=="combo":
            data={"categories":["A","B"],"plots":[{"type":"column","series":[{"name":"甲","values":[1,2]}]},{"type":"line","series":[{"name":"乙","values":[3,1]}]}]}
        if kind in ("treemap","sunburst"):
            data={"levels":[["地区","地区"],["A","B"]],"values":[1,2]}
        if kind=="histogram":
            data={"values":[1,1,2,3,4]}
        if kind=="stock":
            data={"categories":[45001,45002],"open":[1,2],"high":[4,5],"low":[0,1],"close":[2,3]}
        if kind in ("waterfall","funnel","pareto"):
            data={"categories":["A","B"],"values":[1,2]}
        pages.append(OutlineSlide.model_validate({"role":"content","title":kind,"bullets":[{"content":"确认数据","point_ids":["p1"]}],"visual":{"kind":kind,"data":data}}))
    output=await renderer(source,tmp_path,pages,[1]*len(pages),[[] for _ in pages])
    renderer.verify_delivery(output, len(pages))
    result=Presentation(output)
    assert len(result.slides)==len(pages)
    assert result.slides[0]._element.xpath(".//a:buChar")
    assert result.slides[2].shapes[-1].table.cell(2,1).text=="200"
    assert all(page._element.xpath(".//p:graphicFrame") for page in list(result.slides)[3:])
    with ZipFile(output) as z:
        assert any("chartEx" in path for path in z.namelist())
    appended = await renderer.append(output,tmp_path,len(pages),"追加的表格","",pages[2].visual)
    assert Presentation(appended).slides[-1].shapes[-1].has_table
    replaced = await renderer.replace_visual(appended,tmp_path,1,"替换为趋势图",next(p.visual for p in pages if p.title=="line"))
    updated = Presentation(replaced)
    assert any(shape.has_chart for shape in updated.slides[0].shapes)
    assert updated.slides[-1].shapes[-1].has_table
    print(output)


def test_delivery_rejects_wrong_count_and_missing_slide(tmp_path):
    """实际调用技能，分别验证任务页数错误和包内引用损坏。"""
    renderer = PptMasterRenderer(Path(__file__).resolve().parents[1] / "skills")
    source = tmp_path / "source.pptx"
    deck = Presentation()
    deck.slides.add_slide(deck.slide_layouts[6])
    deck.save(source)
    with pytest.raises(ValueError, match="应有 2 页，实际为 1 页"):
        renderer.verify_delivery(source, 2)

    broken = tmp_path / "broken.pptx"
    with ZipFile(source) as original, ZipFile(broken, "w") as output:
        for entry in original.infolist():
            if entry.filename != "ppt/slides/slide1.xml":
                output.writestr(entry, original.read(entry))
    with pytest.raises(ValueError, match="交付检查失败"):
        renderer.verify_delivery(broken, 1)

def test_two_column_template_keeps_both_body_slots(tmp_path):
    from lxml import etree
    from integrations.presentations.template_text_layout import fill_page

    source = tmp_path / "template.svg"
    source.write_text('''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 960 540">
      <g data-pptx-source-ref="slide:1" data-pptx-frame="40 20 880 70"><text fill="#123456">标题</text></g>
      <g data-pptx-source-ref="slide:2" data-pptx-frame="45 150 360 150"><text font-family="Arial">左栏</text></g>
      <g data-pptx-source-ref="slide:3" data-pptx-frame="510 150 360 150"><text font-family="Arial">右栏</text></g>
      <rect id="decoration" x="460" y="150" width="8" height="150"/>
    </svg>''', encoding="utf8")
    output = tmp_path / "filled.svg"
    fill_page(source, output, "新标题", ["左列需要换行以容纳较长的资料说明文字并保持模板的双栏结构", "右列内容"])
    root = etree.parse(output)
    assert root.xpath("string(//*[@data-pptx-source-ref='slide:3']/*[local-name()='text'])") == "右列内容"
    assert len(root.xpath("//*[@data-pptx-source-ref='slide:2']/*[local-name()='text']")) == 1
    label = root.xpath("//*[@data-pptx-source-ref='slide:2']/*[local-name()='text']")[0]
    assert label.text and len(label) >= 1
    assert all("dy" in span.attrib and "y" not in span.attrib for span in label)
    assert "".join(label.itertext()) == "左列需要换行以容纳较长的资料说明文字并保持模板的双栏结构"
    assert root.xpath("//*[@id='decoration']")

def test_ripple_is_editable_geometry_on_page_without_text(tmp_path):
    from lxml import etree
    from integrations.presentations.ppt_master_svg_edits import update_svg
    from models.presentations.production_task import ObjectEdit
    from pydantic import ValidationError

    path = tmp_path / "page.svg"
    path.write_text('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 960 540"><rect id="background"/></svg>')
    update_svg(path, [ObjectEdit(page=5, decoration="ripple", color="#23758C")])
    root = etree.parse(path)
    curves = root.xpath("//*[local-name()='path']")
    assert len(curves) == 4 and all(c.get("stroke") == "#23758C" and " C " in c.get("d") for c in curves)
    assert root.xpath("//*[@id='background']")
    with pytest.raises(ValidationError):
        ObjectEdit(page=5, decoration="ripple", shape_id=2)
