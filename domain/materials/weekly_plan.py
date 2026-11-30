"""校验模型编排的七天示例，将每日行动及其依据转换为普通大纲页。"""

import re

from models.materials.material_summary import MaterialInputPoint
from models.outlines.presentation_outline import OutlineBullet, OutlineSlide


def requests_weekly_plan(message: str) -> bool:
    """识别本轮明确要求的一周安排，避免前轮主题触发重复生成。"""
    period = r"(?:每周|一周|七天|7天|周一[到至]周日)"
    schedule = r"(?:计划|安排|日程|时间表|训练表|餐单|食谱|排期)"
    return bool(re.search(fr"{period}[^。！？；\n]{{0,24}}?{schedule}|{schedule}[^。！？；\n]{{0,8}}?周一[到至]周日", message))


def weekly_plan_slide(text: str, points: list[MaterialInputPoint]) -> OutlineSlide:
    """读取“星期|行动|依据序号”；缺天、重复或越界引用均不可交付为完整计划。"""
    days = {}
    for line in text.splitlines():
        match = re.fullmatch(r"(周[一二三四五六日天])\s*[|｜]\s*([^|｜]+?)\s*[|｜]\s*(\d+)", line.strip())
        if not match:
            continue
        day, action, number = match.groups()
        day = day.replace("天", "日")
        index = int(number)
        if day in days or not 1 <= index <= len(points) or not action.strip():
            raise ValueError("每日安排重复、内容为空或依据序号无效。")
        days[day] = OutlineBullet(content=f"{day}：{action.strip()}", point_ids=[points[index - 1].point_id])
    if len(days) != 7:
        raise ValueError("未完整生成周一至周日的行动安排。")
    return OutlineSlide(role="content", title="每周计划（示例安排）", bullets=[days["周" + d] for d in "一二三四五六日"])


def schedule_slide(text: str, points: list[MaterialInputPoint], kind: str) -> OutlineSlide:
    """周计划校验七天，日计划及其他规划保留模型根据任务选择的时段和顺序。"""
    if kind == "week":
        return weekly_plan_slide(text, points)
    rows: dict[str, OutlineBullet] = {}
    for line in filter(str.strip, text.splitlines()):
        match = re.fullmatch(r"([^|｜]{1,40})[|｜]([^|｜]+)[|｜] *([0-9]+)", line.strip())
        if not match:
            raise ValueError("行动计划缺少时段、行动或资料编号。")
        slot, action, number = (value.strip() for value in match.groups())
        index = int(number)
        if not slot or not action or slot in rows or not 1 <= index <= len(points):
            raise ValueError("时段或引用无效。")
        rows[slot] = OutlineBullet(content=f"{slot}：{action}", point_ids=[points[index-1].point_id])
    if not rows:
        raise ValueError("未生成行动安排。")
    title = "一天计划（示例安排）" if kind == "day" else "行动计划（示例安排）"
    return OutlineSlide(role="content", title=title, bullets=list(rows.values()))


def explicit_schedule_kind(message: str) -> str:
    """旧版分析或精简恢复结果缺少意图字段时，仅匹配本轮的明确请求。"""
    if requests_weekly_plan(message):
        return "week"
    if re.search(r"(一天|一日|每日|每天|今天|明天).{0,20}(计划|安排|规划|日程|餐单|食谱)|安排.{0,10}(一天|今天|明天)", message):
        return "day"
    return "none"
