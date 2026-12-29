"""把JSON消息或multipart问题附件解析成统一内部输入；在这里关闭上传句柄。"""

import json
import logging

from fastapi import Request
from pydantic import ValidationError
from starlette.datastructures import UploadFile

from api.chat.chat_error_mapping import chat_http_error
from api.chat.chat_form_parser import open_chat_form
from config.settings import Settings
from diagnostics.operation_logging import log_operation
from domain.uploads.file_upload_errors import FileUploadError
from domain.uploads.file_upload_validation import validate_upload_metadata
from models.chat.chat_request import ChatAttachmentInput, ChatRequest, ChatSubmission


logger = logging.getLogger(__name__)


@log_operation("chat.get_chat_submission")
async def get_chat_submission(request: Request) -> ChatSubmission:
    """将两种HTTP请求转换成内部输入，上传句柄在退出表单时关闭。

    JSON接受message、可选previous_task_id和授权问题permission_id，非授权表单可附file。文件字节
    拷贝到本请求后关闭表单句柄，不在API层缓存供以后查询。
    """
    try:
        media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if media_type == "application/json":
            return await _parse_json(request)
        if media_type != "multipart/form-data":
            raise FileUploadError("unsupported_media_type", "请发送application/json消息，或multipart/form-data问题与附件。")
        return await _parse_multipart(request)
    except FileUploadError as error:
        logger.warning("event=chat_request_rejected code=%s", error.code)
        raise chat_http_error(error.code, str(error)) from None


async def _parse_json(request: Request) -> ChatSubmission:
    """限制JSON请求大小，并将消息校验为内部提交对象。"""
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 192 * 1024:
            raise FileUploadError("file_too_large", "JSON消息请求超过192 KiB，请勿把文件正文或base64塞入消息。")
    try:
        parameters = ChatRequest.model_validate(json.loads(body))
    except (ValueError, UnicodeError, ValidationError):
        raise FileUploadError("invalid_message", "JSON需要非空message；可选上一轮的previous_task_id。") from None
    return ChatSubmission(**parameters.model_dump())


async def _parse_multipart(request: Request) -> ChatSubmission:
    """校验表单字段及单个文件，退出上下文前复制附件字节。"""
    try:
        settings = Settings()
    except ValidationError:
        raise FileUploadError("configuration_invalid", "附件配置无效，请检查环境变量。") from None
    async with open_chat_form(request, max_file_bytes=settings.upload_max_file_bytes) as form:
        items = form.multi_items()
        names = [name for name, _ in items]
        if len(names) != len(set(names)) or "message" not in names or not set(names) <= {"message", "file", "previous_task_id", "permission_id", "access_permissions"}:
            raise FileUploadError("invalid_fields", "请求含不支持或重复的表单字段。")
        try:
            # multipart 的对象字段以 JSON 文本传输，再交给同一 ChatRequest 校验。
            permission_json = form.get("access_permissions")
            permissions = json.loads(permission_json) if isinstance(permission_json, str) else None
            if permission_json is not None and permissions is None:
                raise ValueError("访问权限必须是对象。")
            parameters = ChatRequest.model_validate({
                "message": form["message"],
                "permission_id": form.get("permission_id"),
                "previous_task_id": form.get("previous_task_id"),
                **({"access_permissions": permissions} if permission_json is not None else {}),
            })
        except (ValidationError, ValueError):
            raise FileUploadError("invalid_message", "请检查message和上一轮的previous_task_id。") from None
        if parameters.permission_id and "file" in form:
            raise FileUploadError("invalid_fields", "授权时不能同时上传附件。")
        if "file" not in form:
            return ChatSubmission(**parameters.model_dump())
        attachment = await read_form_attachment(form["file"], max_file_bytes=settings.upload_max_file_bytes)
        return ChatSubmission(**parameters.model_dump(), attachment=attachment)


async def read_form_attachment(upload: object, *, max_file_bytes: int) -> ChatAttachmentInput:
    """表单关闭前校验并读取单个参考文件，供对话使用。"""
    if not isinstance(upload, UploadFile):
        raise FileUploadError("invalid_fields", "file必须为文件类型，不能是文本路径。")
    name, file_format = validate_upload_metadata(file_name=upload.filename, content_type=upload.content_type)
    content = await _read_attachment_bytes(upload, max_file_bytes=max_file_bytes)
    return ChatAttachmentInput.model_validate({"file_name": name, "format": file_format, "content": content})


async def _read_attachment_bytes(upload: UploadFile, *, max_file_bytes: int) -> bytes:
    """累计检查实际文件字节，不相信单个声明；关闭责任归open_chat_form。"""
    if upload.size is not None and upload.size > max_file_bytes:
        raise FileUploadError("file_too_large", "附件超过UPLOAD_MAX_FILE_BYTES限制。")
    chunks = []
    total = 0
    while chunk := await upload.read(64 * 1024):
        total += len(chunk)
        if total > max_file_bytes:
            raise FileUploadError("file_too_large", "附件实际字节数超过配置上限。")
        chunks.append(chunk)
    return b"".join(chunks)
