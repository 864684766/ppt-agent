"""对话接收消息、可选参考附件和上一轮任务编号。"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from models.chat.access_permissions import AccessPermissions


class ChatRequest(BaseModel):
    """接收消息及可选续轮编号；文件通过 multipart 单独上传。"""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    message: str = Field(min_length=1, max_length=10000, description="用户问题，1–10000字符；用于需求分析和资料整理。")
    access_permissions: AccessPermissions = Field(default_factory=AccessPermissions,
        description="浏览器本次提交的访问权限快照，默认在联网检索或操作外部文件前询问。")
    permission_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$",
        description="仅访问授权按钮提交当前问题编号，同时传原任务编号和选项文字。")
    previous_task_id: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{32}$",
        description="上一轮 SSE result 的任务编号。提供时在当前服务进程内复用上一轮资料，生成新一轮任务。",
    )

    @model_validator(mode="after")
    def check_permission_task(self) -> "ChatRequest":
        """授权只能回复原任务。缺失任务编号时在 HTTP 解析阶段拒绝，不进入模型。"""
        if self.permission_id and not self.previous_task_id:
            raise ValueError("授权需要原任务编号。")
        return self


class ChatAttachmentInput(BaseModel):
    """HTTP接收后形成的内部附件，不从JSON接口直接接受此结构。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    file_name: str = Field(description="通过名称检查、已去除客户端目录的文件名。")
    format: Literal["txt", "md", "pdf", "doc", "docx", "xlsx", "pptx"] = Field(description="扩展名与声明MIME初检后的规范化格式；实际字节仍需内容校验。")
    content: bytes = Field(repr=False, exclude=True, description="接收层取得的文件字节；供资料工作流使用，不进入JSON或日志，检查点仅在服务进程内保留。")


class ChatSubmission(ChatRequest):
    """接收层内部结果：消息加可选附件；不是对外JSON请求契约。"""

    attachment: ChatAttachmentInput | None = Field(default=None, description="接收层从multipart文件创建；JSON不接受附件对象。")
