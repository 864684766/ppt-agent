"""当前汇总请求的增量大纲回调，独立任务之间由 ContextVar 隔离。"""

from collections.abc import Callable
from contextvars import ContextVar

from models.outlines.presentation_outline import PresentationOutline


outline_stream: ContextVar[Callable[[PresentationOutline], None] | None] = ContextVar(
    "outline_stream", default=None,
)
