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
