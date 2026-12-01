"""把用户提供的展示数据映射为技能接受的页面输入。"""
import json
import re
from models.presentations.slide_visual import SlideVisual

VISUAL_NAMES = {"编号列表":"numbered","有序列表":"numbered","列表":"list","清单":"list","表格":"table",
    "柱状图":"column","柱形图":"column","条形图":"bar","折线图":"line","面积图":"area","饼状图":"pie","饼图":"pie",
    "圆环图":"doughnut","环形图":"doughnut","雷达图":"radar","散点图":"scatter","气泡图":"bubble",
    "组合图":"combo","树状图":"treemap","旭日图":"sunburst","直方图":"histogram","帕累托图":"pareto",
    "箱线图":"boxWhisker","瀑布图":"waterfall","漏斗图":"funnel","股票图":"stock","统计图":"column","图表":"column"}


def visual_kind(text):
    return next((kind for name, kind in VISUAL_NAMES.items() if name in text), None)


def read_visual(kind, lines, title):
    """支持原生 JSON、文字条目、竖线分隔表格和分类=数值；没有可靠数据时返回空。"""
    lines = [s.strip() for s in lines if s.strip()]
    if not lines:
        return None
    try:
        if lines[0].startswith("{"):
            data = json.loads("\n".join(lines))
        elif kind in ("list", "numbered"):
            data = {"items": lines}
        elif kind == "table":
            grid = [[cell.strip() for cell in row.strip("|").split("|")] for row in lines]
            if len(grid)<2 or len(grid[0])<2 or any(len(row)!=len(grid[0]) for row in grid):
                return None
            data = {"columns":grid[0],"rows":grid[1:]}
        elif kind in ("pie","doughnut","column","bar","area","line","radar","funnel","waterfall","pareto"):
            rows = [re.fullmatch(r"\s*([^=:：]+?)\s*[=:：]\s*(-?\d{1,12}(?:\.\d{1,6})?)\s*", field)
                    for field in re.split(r"[；;\n，,]", "\n".join(lines))]
            if len(rows)<2 or not all(rows):
                return None
            categories = [r[1] for r in rows]
            values = [float(r[2]) for r in rows]
            if len(set(categories)) != len(rows) or kind in ("pie","doughnut") and (min(values)<0 or max(values)==0):
                return None
            data = {"categories":categories}
            if kind in ("funnel","waterfall","pareto"):
                data["values"]=values
            else:
                data["series"]=[{"name":title,"values":values}]
        else:
            return None
        return SlideVisual(kind=kind,data=data)
    except (ValueError,TypeError):
        return None
