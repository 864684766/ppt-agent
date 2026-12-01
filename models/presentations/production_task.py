"""制作、用户反馈及产物版本的公开契约。"""
from models.outlines.presentation_outline import OutlineSlide
from models.presentations.slide_visual import VisualKind
from typing import Literal
from uuid import UUID
from pydantic import BaseModel, Field, model_validator


class ProductionTask(BaseModel):
    task_id: UUID = Field(description="本进程内的制作任务编号，供查询进度和取消。")
    status: Literal["running", "awaiting_user", "completed", "failed", "cancelled"] = Field(description="当前任务状态。")
    message: str = Field(description="安全进度、询问或失败原因。")
    artifact_id: UUID | None = Field(default=None, description="完成后可下载或预览的独立文件编号。")
    appended_slides: list[OutlineSlide] = Field(default_factory=list, description="成功追加到当前成品的有序正文页，供大纲同步。其他状态为空。")
    parent_id: UUID | None = Field(default=None, description="反馈操作使用的原版本编号，首次生成为空。")
    slide_count: int | None = Field(default=None, description="成功生成的实际页数。")


class FeedbackRequest(BaseModel):
    instruction: str = Field(min_length=1, max_length=2000, pattern=r"\S", description="对当前版本的修改、追加页说明，或对制作 Agent 的补充回答。")


class ProductionSubmission(FeedbackRequest):
    """本次制作任务内部使用的消息，正文由上传解析器填写。"""
    reference: str = Field(default="", description="本次附件解析出的参考文字，未上传时为空。")


class LayoutChoice(BaseModel):
    references: list[int] = Field(description="按输入正文页顺序排列的模板实际页码，每张正文一项，同一参考页可重复使用。")
    visual_pages: list[int] = Field(default_factory=list, description="结构不足以区分时需要视觉核对的候选页码，通常为空。")


class ObjectEdit(BaseModel):
    decoration: Literal["ripple", "wave"] | None = Field(default=None, description="新增页面装饰曲线。ripple 为成组扩散弧线，wave 为平行起伏波浪。操作绑定页码，无需对象编号。")
    page: int = Field(ge=1, description="成品中的实际页码，从1起。")
    shape_id: int | None = Field(default=None, description="该页对象编号。修改页背景时留空。")
    text: str | None = Field(default=None, max_length=4000, description="替换文本，空串表示清空。")
    color: str | None = Field(default=None, pattern="^#[0-9A-Fa-f]{6}$", description="文字颜色，背景操作时为纯色背景。")
    font: str | None = Field(default=None, min_length=1, max_length=100, description="字体名称。")
    size: float | None = Field(default=None, ge=6, le=96, description="字号，单位磅。")
    x: float | None = Field(default=None, ge=0, description="顶层对象距页面左边的英寸数。")
    y: float | None = Field(default=None, ge=0, description="顶层对象距页面顶边的英寸数。")
    width: float | None = Field(default=None, gt=0, description="新宽度，英寸。")
    height: float | None = Field(default=None, gt=0, description="新高度，英寸。")


    @model_validator(mode="after")
    def validate_decoration(self):
        if self.decoration and self.model_dump(exclude_none=True).keys() - {"page", "decoration", "color"}:
            raise ValueError("装饰操作仅接受页码、效果和可选线条颜色。")
        return self


class FeedbackPlan(BaseModel):
    question: str = Field(default="", description="对象或要求不明确时要向用户询问的具体问题。")
    edits: list[ObjectEdit] = Field(default_factory=list, max_length=200, description="已定位的样式或文字修改列表。")

class AppendPageRequest(BaseModel):
    title: str = Field(min_length=1,max_length=200,pattern=r"\S",description="新增正文页标题，排在结束页之前。")
    body: str = Field(default="",max_length=1000,description="该页可编辑正文，允许换行或留空。")

class ProjectionCopy(BaseModel):
    pages: list[list[str]] = Field(description="按所给页面顺序，每页1至4条独立、简短的演示要点，每条最多48个字符。")


class PlannedAppendPage(BaseModel):
    title: str = Field(min_length=1, max_length=200, pattern=r"\S", description="本页独立主题标题。")
    lines: list[str] = Field(default_factory=list, max_length=4, description="文字页的独立短句，按放映顺序填写。统计页留空。")
    visual_kind: VisualKind | None = Field(default=None, description="本页展示形式，统计比较选择柱形或条形图，普通正文留空。")


class RevisionIntent(BaseModel):
    """当前成品的单次自然语言反馈，可进入澄清后再分析。"""
    append_pages: list[PlannedAppendPage] = Field(default_factory=list, description="按用户顺序列出全部新增页面，每个独立主题占一项。")
    action: Literal["append", "edit", "clarify"] = Field(description="新增一页、修改已有页面或询问用户。")
    visual_kind: VisualKind | None = Field(default=None, description="新增或替换整页展现形式时选择列表、表格或技能图表类型，否则为空。")
    pages: list[int] = Field(default_factory=list, description="编辑涉及的真实页码，从1起；整份或无法定位时为空。")
    decoration: Literal["ripple", "wave"] | None = Field(default=None, description="单纯添加扩散波纹或起伏波浪装饰的编辑意图，页码填 pages。")
    template_typography: bool = Field(default=False, description="指定页面或整份演示文稿采用当前模板风格统一文字格式，且无改写文案、指定样式值或其他操作。")
    layout_only: bool = Field(default=False, description="只要求优化排版、分隔标题正文且无指定颜色、文字或坐标时为真。")
    title: str = Field(default="", max_length=200, description="新增页标题，append 时必填。")
    body: str = Field(default="", max_length=1000, description="新增页正文，可为空。")
    question: str = Field(default="", max_length=500, description="clarify 时向用户提出的具体问题。")

    @model_validator(mode="after")
    def require_payload(self):
        if self.action == "append" and not self.append_pages and not self.title.strip():
            raise ValueError("新增页缺少标题。")
        if self.action == "clarify" and not self.question.strip():
            raise ValueError("澄清缺少问题。")
        return self
class ChartObservation(BaseModel):
    label: str = Field(min_length=1, max_length=100, description="分类名称或时点。")
    value: float = Field(allow_inf_nan=False, description="与同组其他观测口径一致的有限数值。")
    source: int = Field(ge=1, description="包含该观测的网页序号，从 1 起。")


class ClarificationDecision(BaseModel):
    """制作模型根据当前问题、用户授权与已有资料选择下一步。"""
    action: Literal["answer", "search", "gap"] = Field(description="给出可执行的决定、查询公开资料，或指出仍缺少的事实。")
    text: str = Field(min_length=1, max_length=4000, description="决定及数据、精简的公开主题查询词，或具体资料缺口。")
    sources: list[int] = Field(default_factory=list, description="用于决定的已读取网页序号，从 1 起。")

    chart_title: str = Field(default="", max_length=180, description="搜集分类数值时的指标、时段、单位或量表。")
    observations: list[ChartObservation] = Field(default_factory=list, max_length=20, description="分类统计图使用的逐项观测，仅从已读取网页提取。")

class WorkspaceIntent(BaseModel):
    target: Literal["outline", "presentation"] = Field(description="普通需求完善大纲。明确要求编辑成品中的具体页面时取 presentation。")
