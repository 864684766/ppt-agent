"""为每个 HTTP 请求设置独立的 LangSmith 追踪上下文。"""

from starlette.types import ASGIApp, Receive, Scope, Send


class LangSmithTracingMiddleware:
    """只处理追踪上下文，不读取或修改请求和响应正文。"""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        tracing = scope["app"].state.langsmith_tracing
        with tracing.context():
            await self._app(scope, receive, send)
