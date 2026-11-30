"""chat中的OSS模板处理：组装下载能力，再复用已有PPTX文字读取。"""

from api.templates.template_download import download_template
from pydantic import ValidationError
from fastapi import HTTPException

from api.chat.chat_attachment_processing import read_chat_attachment
from config.settings import Settings
from diagnostics.operation_logging import log_operation
from models.chat.chat_request import ChatAttachmentInput
from models.chat.chat_response import ChatTemplateResponse


@log_operation("chat.read_template")
async def read_chat_template(template_key: str) -> ChatTemplateResponse:
    """下载模板并提取实际幻灯片文字，不调用AI/视觉/渲染，也不修改文件。

    SDK连接和下载流在线程中关闭。取消等待不保证立即终止下载线程，其连接/读取
    超时及文件大小上限仍生效；解析阶段也由独立读取模块在线程中处理。
    """
    try:
        settings = Settings()
    except ValidationError:
        raise HTTPException(503, detail={"code": "storage_configuration_invalid", "message": "OSS模板配置无效，请检查环境变量。"}) from None

    content = await download_template(template_key, settings)
    # OSS Key不是本地路径，只取最后一段作展示。真实下载仍使用完整template_key。
    parsed = await read_chat_attachment(
        ChatAttachmentInput(file_name=template_key.rsplit("/", 1)[-1], format="pptx", content=content),
        max_file_bytes=settings.s3_template_max_file_bytes,
    )
    return ChatTemplateResponse(object_key=template_key, **parsed.model_dump())
