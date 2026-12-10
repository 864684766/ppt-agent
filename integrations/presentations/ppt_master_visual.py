"""将技能原生数据放入导入的页面，PPTX 对象及图表工作簿由 ppt-master 导出。"""
import json
import runpy
from lxml import etree
from integrations.presentations.ppt_master_svg_edits import SVG
from integrations.presentations.template_text_layout import fill_page


def write_visual(path, destination, title, visual, scripts):
    """以 path 参考页生成视觉页面 SVG，写入 destination。

    title 是页面标题，visual 提供展示类型及结构化数据，scripts 是技能脚本目录。
    列表复用文字排版；表格和图表写入供技能导出的原生对象数据。
    解析、绘制或文件写入失败时异常向上传播。
    """
    # 禁止 XML 外部实体和网络访问；viewBox 提供页面的坐标范围。
    tree = etree.parse(path, etree.XMLParser(resolve_entities=False,no_network=True))
    root = tree.getroot()
    _, _, w, h = map(float,root.get("viewBox").split())
    if visual.kind in ("list", "numbered"):
        items = [("• " if visual.kind == "list" else f"{i}. ") + item
                 for i, item in enumerate(visual.data["items"], 1)]
        fill_page(path, destination, title, items)
        return

    # 优先使用原生图表/表格的区域，其次取参考页中最大的正文区域。
    groups = [g for g in root if g.get("data-pptx-source-ref", "").startswith("slide:")]
    frames = {g: tuple(map(float, g.get("data-pptx-frame").split())) for g in groups if g.get("data-pptx-frame")}
    text_groups = [g for g in frames if list(g.iter(SVG + "text"))]
    heading = min(text_groups, key=lambda g: frames[g][1], default=None)
    regions = [g for g, (x, y, width, height) in frames.items() if g is not heading and
               width >= w*.32 and height >= h*.25 and (g in text_groups or g.get("data-pptx-replace-with") in ("table","chart"))]
    chosen = max(regions, key=lambda g: (g.get("data-pptx-replace-with") in ("table","chart"), frames[g][2]*frames[g][3]), default=None)
    x, y, width, height = frames[chosen] if chosen is not None else (w*.08,h*.22,w*.84,h*.68)
    for group in groups:
        if group is heading:
            continue
        frame = frames.get(group)
        # 替换正文区的示例对象。保留区外配图、装饰和整页底图。
        overlaps = frame and frame[0] < x+width and frame[0]+frame[2] > x and frame[1] < y+height and frame[1]+frame[3] > y
        backdrop = frame and frame[2] >= .97*w and frame[3] >= .97*h
        if group in text_groups or (overlaps and not backdrop):
            root.remove(group)
    tx, ty, tw, th = frames[heading] if heading is not None else (w*.07,h*.05,w*.86,h*.11)
    parent = heading if heading is not None else root
    style = {}
    for node in list(parent.iter(SVG+"text")) if heading is not None else []:
        if not style:
            style = {k:node.get(k) for k in ("fill","font-family","font-weight") if node.get(k)}
        node.getparent().remove(node)
    size = min(36, th*.72, (tw-8)/max(1,len(title)*1.2))
    node = etree.SubElement(parent,SVG+"text",x=str(tx+4),y=str(ty+th*.5+size*.32), **style)
    node.set("font-size",str(size))
    node.text = title
    # 将表格或图表数据写到 SVG metadata，导出时由技能创建对应原生对象。
    is_table=visual.kind=="table"
    group=etree.SubElement(root,SVG+"g",id="slide-data")
    group.set("data-pptx-replace-with","table" if is_table else "chart")
    group.set("data-pptx-native-authority","json")
    payload={**visual.data,"name":"slide-data","x":x,"y":y,"width":width,"height":height}
    if is_table:
        payload["schema"]="ppt-master.semantic-table.v2"
    else:
        payload.update(type=visual.kind)
        payload.setdefault("show_legend",True)
    etree.SubElement(group,SVG+"metadata",type="application/json").text=json.dumps(payload,ensure_ascii=False)
    # 常规图表的 SVG 视图也复用技能自己的绘制函数。
    preview=None
    if not is_table:
        # run_path 加载技能脚本并取得绘图函数；此处用于生成 SVG 预览。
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
