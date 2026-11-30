"""确保一周计划覆盖七天，每个行动都能还原到实际输入要点。"""

import pytest

from domain.materials.weekly_plan import requests_weekly_plan, weekly_plan_slide
from models.materials.material_summary import MaterialInputPoint, MaterialReference


@pytest.mark.parametrize(("message", "expected"), [
    ("做一份每周采购计划", True), ("请给我一周餐单", True), ("追加一周学习时间表", True),
    ("我们每周采购一次，做一份供应商介绍", False), ("介绍每周学习时长的统计结果", False),
])
def test_weekly_request_uses_the_requested_format(message: str, expected: bool) -> None:
    assert requests_weekly_plan(message) is expected


@pytest.mark.parametrize("invalid", ["", "缺天", "重复", "错误引用"])
def test_weekly_plan_requires_seven_cited_days(invalid: str) -> None:
    assert requests_weekly_plan("在这个基础上再追加一个每周健身计划")
    points = [MaterialInputPoint(point_id="p1", content="每周有氧训练五次", references=[
        MaterialReference(kind="web", source_id="w1")])]
    lines = [f"周{day}|快走半小时|1" for day in "一二三四五六日"]
    if invalid == "缺天":
        lines.pop()
    elif invalid == "重复":
        lines[-1] = lines[0]
    elif invalid == "错误引用":
        lines[-1] = "周日|休息|2"
    if invalid:
        with pytest.raises(ValueError):
            weekly_plan_slide("\n".join(lines), points)
    else:
        slide = weekly_plan_slide("\n".join(lines), points)
        assert len(slide.bullets) == 7 and all(b.point_ids == ["p1"] for b in slide.bullets)
