"""接收制作反馈或确认答复，支持纯文字 JSON 和带单个参考附件的表单。"""
from fastapi import Request
from pydantic import ValidationError

from api.chat.chat_attachment_processing import read_chat_attachment
from api.chat.chat_error_mapping import chat_http_error
from api.chat.chat_form_parser import open_chat_form
from api.chat.chat_request_parser import read_form_attachment
from config.settings import Settings
from domain.uploads.file_upload_errors import FileUploadError
from models.presentations.production_task import FeedbackRequest, ProductionSubmission


FEEDBACK_BODY = {"requestBody": {"required": True, "content": {
    "application/json": {"schema": FeedbackRequest.model_json_schema()},
    "multipart/form-data": {"schema": {"type": "object", "required": ["instruction"], "properties": {
        "instruction": FeedbackRequest.model_json_schema()["properties"]["instruction"],
        "file": {"type": "string", "format": "binary", "description": "可选单个参考附件。"},
    }}},
}}}


async def read_production_submission(request: Request) -> ProductionSubmission:
    """复用聊天附件的读取和限额。解析失败时保留等待中的制作任务。"""
    media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    reference = ""
    try:
        if media_type == "multipart/form-data":
            limit = Settings().upload_max_file_bytes
            async with open_chat_form(request, max_file_bytes=limit) as form:
                names = [key for key, _ in form.multi_items()]
                if len(names) != len(set(names)) or set(names) - {"file", "instruction"}:
                    raise FileUploadError("invalid_fields", "仅支持一个 instruction 和一个可选 file。")
                body = FeedbackRequest.model_validate({"instruction": form.get("instruction")})
                attachment = await read_form_attachment(form["file"], max_file_bytes=limit) if "file" in form else None
            if attachment:
                parsed = await read_chat_attachment(attachment)
                reference = "\n".join(block.text for block in parsed.content.blocks).strip()
                if not reference:
                    raise FileUploadError("invalid_fields", "附件中未读取到可用文字，请更换文件。")
        elif media_type == "application/json":
            body = FeedbackRequest.model_validate(await request.json())
        else:
            raise FileUploadError("unsupported_media_type", "请提交 JSON 或 multipart/form-data。")
    except FileUploadError as error:
        raise chat_http_error(error.code, str(error)) from None
    except (ValidationError, ValueError):
        raise chat_http_error("invalid_message", "请填写 1 至 2000 字的制作要求。") from None
    return ProductionSubmission(instruction=body.instruction, reference=reference)
