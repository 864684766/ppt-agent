"""传给 ppt-master 的页面展现形式；图表数据使用技能原生 JSON 契约。"""
from typing import Literal
from pydantic import BaseModel, Field, JsonValue, model_validator

VisualKind = Literal["list", "numbered", "table", "column", "bar", "line", "area", "pie", "doughnut",
                     "pieOfPie", "barOfPie", "radar", "radarMarkers", "radarFilled", "scatter", "bubble",
                     "combo", "treemap", "sunburst", "histogram", "pareto", "boxWhisker", "waterfall", "funnel", "stock"]


class SlideVisual(BaseModel):
    kind: VisualKind = Field(description="列表、编号列表、表格或 ppt-master 支持的原生图表类型。")
    data: dict[str, JsonValue] = Field(description="列表为 items，表格为 columns/rows，图表为技能 native-data.md 定义的分类、系列或专用数据。")

    @model_validator(mode="after")
    def require_data(self):
        if self.kind in ("list", "numbered"):
            items = self.data.get("items")
            if not isinstance(items, list) or not items or not all(isinstance(s, str) and s.strip() for s in items):
                raise ValueError("列表需要非空文字条目。")
        elif self.kind == "table":
            if not self.data.get("rows"):
                raise ValueError("表格需要实际数据行。")
        elif not any(self.data.get(key) for key in ("series","values","plots","open")):
            raise ValueError("图表需要实际数值。")
        return self
