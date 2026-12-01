"""根据用户引用的页面文字或页码定位，并修复已确认的双文本框重叠。"""
import re

from models.presentations.production_task import ObjectEdit


def referenced_pages(pages, message):
    """使用完整文字匹配，忽略空格。只认实际存在的页码。"""
    compact = "".join(message.split())
    numbers = {int(n) for n in re.findall(r"第(\d+)页", compact)}
    for number, objects in enumerate(pages, 1):
        for shape in objects:
            text = "".join(shape["text"].split())
            if len(text) >= 6 and text in compact:
                numbers.add(number)
                break
    return sorted(numbers)


def simple_layout_request(pages, message):
    """去掉引用的页面内容，仅当剩余文字完全是布局请求时走确定性排版。"""
    compact = "".join(message.split())
    for page in pages:
        for shape in page:
            label = "".join(shape["text"].split())
            if len(label) >= 6:
                compact = compact.replace(label, "")
    if not re.search(r"排版|重叠", compact):
        return False
    rest = re.sub(r"第[0-9]+页|排版|重叠|调整|重新|美观|大方|标题|正文|这一页|还有|这两页|样式|要求|你都需要|请|解决|修改|的|与|和|了|[，。、：,:]", "", compact)
    return not rest


def repair_text_overlap(pages, numbers, width, height):
    """只处理标题和正文同框的简单页面，复杂布局交给对象编辑规划。"""
    edits = []
    for n in numbers:
        boxes = [s for s in pages[n-1] if s["text"]]
        if len(boxes) != 2 or any(s["space"] != "slide" for s in boxes):
            return []
        title, body = boxes
        if title["box"] != body["box"]:
            return []
        for shape, top, h, size in [(title, .10, .17, 30), (body, .34, .38, 21)]:
            edits.append(ObjectEdit(page=n, shape_id=shape["id"], x=title["box"][0], y=height*top,
                                   width=title["box"][2], height=title["box"][3], size=size))
    return edits


def whole_deck_typography(message):
    """识别明确要求沿用模板的全篇文字美化。含额外条件的反馈由意图模型处理。"""
    compact = re.sub(r"[，,。！!、\s]", "", message)
    if not (re.search("整体|全篇|整份|所有页|全稿", compact) and "模板" in compact
            and re.search("文字|字体|排版|格式", compact)):
        return False
    words = (r"整体|全篇|整份|所有页|全稿|演示文稿|幻灯片|PPT|文字|字体|排版|格式|样式|模板|风格|"
             r"保持|一致|统一|调整|优化|美观|大方|保证|按照|沿用|一下|并且|以及|需要|请|和|是|再|的|上|要")
    return not re.sub(words, "", compact)



def page_typography_request(message):
    """仅匹配指定页沿用当前模板的文字样式要求；混合操作交由意图模型分析。"""
    words = (r"第\s*\d+\s*页|文字|字体|正文|标题|排版|格式|样式|风格|模板|当前|"
             r"不太相符|不相符|不太一致|不一致|保持|一致|统一|匹配|相符|协调|"
             r"重新|分析|调整|优化|美观|大方|保证|按照|沿用|一下|并且|以及|需要|请|你|和|与|的|要|[\s，。、,！!]")
    return bool(re.search(r"第\s*\d+\s*页", message) and re.search("样式|风格|模板", message)
                and re.search("文字|字体|正文|标题|排版", message) and not re.sub(words, "", message))
