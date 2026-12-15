"""创建受应用生命周期管理的 LangSmith 追踪客户端。"""

from contextlib import contextmanager
from collections.abc import Iterator

from langsmith import Client, tracing_context
from langsmith.address import AgentAddress

from config.settings import Settings


class LangSmithTracing:
    """仅在请求上下文中启用追踪，按配置分别隐藏输入和输出，客户端由应用关闭。"""

    def __init__(self, settings: Settings) -> None:
        self._enabled = settings.langsmith_tracing
        self._client: Client | None = None
        self._address: AgentAddress | None = None
        if self._enabled:
            if not settings.langsmith_api_key.get_secret_value() or not settings.langsmith_agent_id.strip():
                raise ValueError("启用LangSmith追踪时必须配置API密钥和Agent标识。")
            self._client = Client(api_url=settings.langsmith_endpoint,
                                  api_key=settings.langsmith_api_key.get_secret_value(),
                                  workspace_id=settings.langsmith_workspace_id or None,
                                  hide_inputs=settings.langsmith_hide_inputs,
                                  hide_outputs=settings.langsmith_hide_outputs)
            self._address = AgentAddress(kind="AGENT", id=settings.langsmith_agent_id,
                                         environment=settings.langsmith_agent_environment.upper())  # type: ignore[typeddict-item]

    @contextmanager
    def context(self) -> Iterator[None]:
        """设置当前请求的追踪上下文；关闭时覆盖外部环境中的自动追踪。"""
        with tracing_context(enabled=self._enabled, client=self._client, address=self._address):
            yield

    def close(self) -> None:
        """发送等待中的追踪并关闭客户端；未启用时不做任何操作。"""
        if self._client is not None:
            try:
                self._client.flush(timeout=5)
            finally:
                self._client.close()
