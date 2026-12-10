"""对 ppt-master 导入的目标 SVG 应用经校验的反馈，导出统一交给技能。"""
from lxml import etree

SVG = "{http://www.w3.org/2000/svg}"


def _add_curves(root, width, height, effect, color):
    """在页面底缘绘制开放贝塞尔曲线，交给技能导出为可编辑自由曲线。"""
    for index in range(4):
        if effect == "ripple":
            x = width * (.56 - index * .075)
            y = height * (.95 - index * .035)
            path = f"M {x} {height*.985} C {x+width*.10} {y} {width*.78} {y-height*.04} {width*.97} {y}"
        else:
            y = height * (.90 + index * .022)
            path = f"M {width*.03} {y} C {width*.32} {y-height*.09} {width*.64} {y+height*.07} {width*.97} {y-height*.025}"
        etree.SubElement(root, SVG+"path", id=f"revision-{effect}-{index+1}",
                         d=path, fill="none", stroke=color or "#6497AB",
                         attrib={"stroke-width": str(round(height*.003, 2))})


def update_svg(path, edits):
    """按 edits 修改 path 对应页面的 SVG 文件，成功后写回同一路径。

    edits 是目标页的对象编辑列表；不支持的对象、越界位置或非法背景操作会抛出 ValueError。
    调用方负责将页面重新导出为 PPTX。
    """
    # 禁止 XML 外部实体及网络访问；后续通过对象来源编号定位实际页面对象。
    tree = etree.parse(path, etree.XMLParser(resolve_entities=False, no_network=True))
    root = tree.getroot()
    _, _, width, height = map(float, root.get("viewBox").split())
    for edit in edits:
        if edit.decoration:
            _add_curves(root, width, height, edit.decoration, edit.color)
            continue
        if edit.shape_id is None:
            if not edit.color or edit.model_dump(exclude_none=True).keys() - {"color","page"}:
                raise ValueError("背景需指定单一颜色")
            rect = etree.Element(SVG+"rect", id="revision-background", x="0", y="0", width=str(width), height=str(height), fill=edit.color)
            # 初始满幅图片或矩形可能承载背景；让新颜色置于背景之上、页面对象之下。
            first = next((child for child in root if child.get("data-pptx-source-ref","").startswith("slide:")), None)
            root.insert(root.index(first) if first is not None else 0, rect)
            continue
        # 编号必须唯一命中，避免把修改应用到错误对象。
        matches = root.xpath(".//*[@data-pptx-source-ref=$ref]", ref=f"slide:{edit.shape_id}")
        if len(matches) != 1:
            raise ValueError("找不到可编辑的模板对象")
        obj = matches[0]
        text_nodes = list(obj.iter(SVG+"text"))
        if any(value is not None for value in (edit.text,edit.color,edit.size,edit.font)) and not text_nodes:
            raise ValueError("对象没有文字")
        if edit.text is not None:
            node = text_nodes[0]
            for child in list(node):
                node.remove(child)
            node.text = edit.text
            for extra in text_nodes[1:]:
                extra.getparent().remove(extra)
            text_nodes = [node]
        for text in text_nodes:
            for node in text.iter():
                for key, value in (("fill",edit.color),("font-family",edit.font),("font-size",edit.size and edit.size*96/72)):
                    if value is not None:
                        node.set(key,str(value))
        if any(v is not None for v in (edit.x,edit.y,edit.width,edit.height)):
            if obj.getparent() is not root or not obj.get("data-pptx-frame"):
                raise ValueError("只能移动具有页面坐标的顶层对象")
            x,y,w,h = map(float,obj.get("data-pptx-frame").split())
            # 输入的几何值以英寸计，SVG 这里按每英寸 96 个单位换算。
            nx,ny,nw,nh = [old if v is None else v*96 for v,old in zip((edit.x,edit.y,edit.width,edit.height),(x,y,w,h))]
            if nw<=0 or nh<=0 or nx+nw>width+.1 or ny+nh>height+.1 or w<=0 or h<=0:
                raise ValueError("位置或尺寸超出可编辑范围")
            # 外层坐标变换同步移动形状几何与文字。平移时保留字号与比例。
            if obj.get("data-pptx-prst") == "rect" and text_nodes:
                obj.set("data-pptx-frame", f"{nx:.2f} {ny:.2f} {nw:.2f} {nh:.2f}")
                for child in obj:
                    if child.get("data-pptx-part") == "geometry" and child.tag == SVG+"path":
                        child.set("d", f"M {nx} {ny} L {nx+nw} {ny} L {nx+nw} {ny+nh} L {nx} {ny+nh} Z")
                for node in text_nodes:
                    for label in node.iter():
                        for axis, old, new, ratio in (("x",x,nx,nw/w),("y",y,ny,nh/h)):
                            if axis in label.attrib:
                                label.set(axis,str(round(new+(float(label.get(axis))-old)*ratio,2)))
            else:
                obj.set("transform", f"matrix({nw/w} 0 0 {nh/h} {nx-x*nw/w} {ny-y*nh/h}) " + obj.get("transform",""))
    tree.write(path,encoding="utf8")

