"""从当前编辑的大纲构建成品的 HTTP 输入与输出。"""
from uuid import UUID
from pydantic import BaseModel, Field
from models.outlines.presentation_outline import PresentationOutline


class PresentationBuildRequest(BaseModel):
    outline: PresentationOutline = Field(description="前端编辑后的完整大纲，页面按列表顺序生成。")
    template_key: str = Field(min_length=1, max_length=1024, pattern=r"\S", description="模板列表返回的实际 object_key，必填且至少包含一个非空白字符，按原样下载验证。")


class PresentationBuildResponse(BaseModel):
    artifact_id: UUID = Field(description="本次独立生成文件的编号，可用于下载与预览。")
    slide_count: int = Field(description="实际生成的页面数。")
