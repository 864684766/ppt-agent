"""将技能原生数据放入导入的页面，PPTX 对象及图表工作簿由 ppt-master 导出。"""
import json
import runpy
from lxml import etree
from integrations.presentations.ppt_master_svg_edits import SVG


def write_visual(path, destination, title, visual, scripts):
    tree = etree.parse(path, etree.XMLParser(resolve_entities=False,no_network=True))
    root = tree.getroot()
    _, _, w, h = map(float,root.get("viewBox").split())
    for child in list(root):
        if child.get("data-pptx-source-ref","").startswith("slide:") or child.tag == SVG+"text":
            root.remove(child)

    def text(parent,x,y,value,size):
        node = etree.SubElement(parent,SVG+"text",x=str(x),y=str(y),fill="#23435A")
        node.set("font-size",str(size))
        node.text=value

    text(root,w*.07,h*.13,title,min(36,w*.84/max(1,len(title))))
    if visual.kind in ("list","numbered"):
        items=visual.data["items"]
        for i,item in enumerate(items):
            prefix="• " if visual.kind=="list" else f"{i+1}. "
            text(root,w*.09,h*(.24+.68*i/len(items)),prefix+item,min(26,h*.54/len(items),w*.8/(len(item)+4)))
    else:
        is_table=visual.kind=="table"
        group=etree.SubElement(root,SVG+"g",id="slide-data")
        group.set("data-pptx-replace-with","table" if is_table else "chart")
        group.set("data-pptx-native-authority","json")
        payload={**visual.data,"name":"slide-data","x":w*.08,"y":h*.21,"width":w*.84,"height":h*.70}
        if is_table:
            payload["schema"]="ppt-master.semantic-table.v2"
        else:
            payload.update(type=visual.kind)
            payload.setdefault("show_legend",True)
        etree.SubElement(group,SVG+"metadata",type="application/json").text=json.dumps(payload,ensure_ascii=False)
        # 常规图表的 SVG 视图也复用技能自己的绘制函数。
        preview=None
        if not is_table:
            render=runpy.run_path(str(scripts/"pptx_to_svg/normalized_chart_svg.py"))["render_normalized_chart_svg"]
            preview=render(payload,[])
        if preview:
            fragment=etree.fromstring(f'<svg xmlns="{SVG[1:-1]}">{preview}</svg>'.encode())
            group.extend(list(fragment))
        else:
            # 表格以及无 SVG 预览器的高级图表，最终预览取原生对象的 PDF 渲染。
            etree.SubElement(group,SVG+"rect",x=str(payload["x"]),y=str(payload["y"]),
                             width=str(payload["width"]),height=str(payload["height"]),fill="#FFFFFF")
    tree.write(destination,encoding="utf8")
