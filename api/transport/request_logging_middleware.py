"""记录HTTP请求的生命周期；覆盖SSE发送周期，不读取请求体或响应正文。"""

import logging
from time import perf_counter
from uuid import uuid4

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from diagnostics.log_context import request_id
from diagnostics.operation_logging import operation_scope


logger = logging.getLogger(__name__)


class RequestLoggingMiddleware:
    """为每次HTTP请求关联日志，记录状态、耗时和响应是否发送完毕。

    请求编号由服务器生成并放入X-Request-ID响应头；它只用于排查日志，
    不是用户、会话或业务任务编号。中间件不读取请求正文或响应正文。

    这里直接实现ASGI接口，而不是使用BaseHTTPMiddleware，目的是让日志
    覆盖流式响应的发送过程。HTTP 200只说明响应头的状态，不代表SSE流中的
    模型调用一定成功；需要结合后续事件和业务日志判断。
    """

    def __init__(self, app: ASGIApp) -> None:
        """接收下游ASGI应用；FastAPI在注册中间件时负责传入。"""
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """包装一次ASGI调用；异常和取消继续向外传播，不转换业务响应。

        scope描述连接类型等信息；receive用于接收客户端事件，send用于发送
        响应事件。三个参数由ASGI服务器传入，生命周期由服务器管理。
        """
        # lifespan、WebSocket等非HTTP连接直接交给下游，不创建HTTP请求日志。
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        # 每个请求生成新的十六进制编号。ContextVar让异步并发请求的编号互不干扰；
        # token保存设置前的上下文，最后必须用它恢复，避免编号影响后续操作。
        identifier = uuid4().hex
        token = request_id.set(identifier)
        # 初始值表示尚未收到响应头、尚未发送最后一个正文事件、尚未观察到断连。
        # disconnected只反映下游实际调用receive时观察到的事件，不保证发现所有断连。
        status_code: int | None = None
        completed = False
        disconnected = False
        # perf_counter用于测量经过时间，差值换算为毫秒；不是日历时间。
        started = perf_counter()

        async def receive_with_status() -> Message:
            """转发客户端事件，并在观察到断连时更新外层请求状态。"""
            # nonlocal允许内部函数修改外层变量，而不是创建同名局部变量。
            nonlocal disconnected
            message = await receive()
            if message["type"] == "http.disconnect":
                disconnected = True
            return message

        async def send_with_id(message: Message) -> None:
            """转发响应事件；在响应头加入编号，并判断最终正文是否成功发送。"""
            nonlocal status_code, completed
            if message["type"] == "http.response.start":
                # 响应头事件携带HTTP状态；去掉下游同名头，确保客户端看到本次生成的编号。
                # ASGI头使用字节，比较时转小写以兼容不同大小写写法。
                status_code = message["status"]
                headers = [(key, value) for key, value in message.get("headers", []) if key.lower() != b"x-request-id"]
                message = {**message, "headers": [*headers, (b"x-request-id", identifier.encode("ascii"))]}
            await send(message)
            # 只有send成功返回，且more_body为False或缺省时，才表示最后一段已交给服务器。
            # SSE可能先发送多段正文，所以不能在收到响应头时就标记完成。
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                completed = True

        try:
            # 操作范围负责记录开始、结束、失败或取消，并建立operation_id关联。
            with operation_scope(logger, "http.request"):
                try:
                    # 将包装后的receive/send交给下游；正文内容本身不经过日志记录。
                    await self._app(scope, receive_with_status, send_with_id)
                finally:
                    # 不论下游成功还是抛错都记录结果摘要。路由可能尚未匹配；记录模板
                    # 而非原始URL或查询串，避免参数和资料编号进入日志。
                    route = scope.get("route")
                    route_name = getattr(route, "path", "unmatched")
                    level = logging.INFO
                    # 4xx通常是可处理的客户端请求问题，5xx表示服务端错误。
                    # 没有收到响应头时status_code仍为None，异常由操作范围另行记录。
                    if status_code is not None and status_code >= 500:
                        level = logging.ERROR
                    elif status_code is not None and status_code >= 400:
                        level = logging.WARNING
                    logger.log(
                        level, "event=http_result route=%s status=%s response_complete=%s disconnected=%s duration_ms=%.2f",
                        route_name, status_code, completed, disconnected, (perf_counter() - started) * 1000,
                    )
        finally:
            # 无论完成、失败还是取消，都恢复进入本次请求前的日志上下文。
            request_id.reset(token)
