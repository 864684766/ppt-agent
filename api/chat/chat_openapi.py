"""对话接口的文档声明；运行时校验仍由chat_request_parser执行。

同一路径支持JSON和multipart，不能只使用一个普通Body模型表示。
此模块仅保存OpenAPI描述，不读取配置、处理文件或创建模型。
"""

from models.chat.chat_request import ChatRequest
from models.chat.chat_response import ChatErrorResponse
from typing import Any


CHAT_RESPONSES: dict[int | str, dict[str, Any]] = {
    code: {"model": ChatErrorResponse} for code in (400, 404, 413, 415, 422, 502, 503)
}
# 显式声明 FastAPI 接受的字典类型，避免静态检查器把嵌套字面量推断得过窄。
CHAT_STREAM_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "SSE事件流：start、progress、result或error。",
        "content": {"text/event-stream": {"schema": {"type": "string"}}},
    },
    **CHAT_RESPONSES,
}
# JSON允许message 和可选 previous_task_id；附件必须以multipart文件字段发送，不能塞入base64。
CHAT_REQUEST_BODY = {"requestBody": {"required": True, "content": {
    "application/json": {"schema": ChatRequest.model_json_schema()},
    "multipart/form-data": {"schema": {
        "type": "object", "required": ["message"], "additionalProperties": False,
        "properties": {
            "message": ChatRequest.model_json_schema()["properties"]["message"],
            "permission_id": ChatRequest.model_json_schema()["properties"]["permission_id"],
            "access_permissions": {"type": "string", "description": "可选 JSON 文本，含 full_access 和 scopes（技能工具使用 tool:工具名）；未提交时联网检索和外部文件操作前询问。"},
            "previous_task_id": ChatRequest.model_json_schema()["properties"]["previous_task_id"],
            "file": {"type": "string", "format": "binary", "description": "可选单个参考文件；需求分析选择文件时解析和提炼。"},
        },
    }},
}}}
