# API 目录

API 层负责 HTTP 接入、传输及运行资源的组装；资料规则和模型数据契约仍分别位于 domain、workflows 和 models。

| 目录或文件 | 职责 |
| --- | --- |
| `api_router.py` | 汇总健康检查及业务路由，统一设置业务版本前缀。 |
| `routes/` | 声明 HTTP 路径和 FastAPI 路由入口。 |
| `chat/` | 聊天请求解析、附件和模板处理、资料工作流运行资源、SSE 事件编排及响应组装。 |
| `templates/` | 模板资源接口的存储客户端和目录组装。 |
| `transport/` | HTTP 请求日志中间件和通用 SSE 编码。 |

`main.py` 负责应用生命周期并持有运行资源。SSE 接口为 `/ppt-agent/v1/chat/stream`。续轮请求携带 `previous_task_id`，从当前进程的资料检查点读取已提炼要点，生成本轮结果。[接口调试说明](../docs/调试/接口调试说明.md)

## 运行时初始化

`main.py` 在服务生命周期启动时调用 [material_agent_runtime.py](chat/material_agent_runtime.py)，组装固定资料 Agent 和网页、资料工作流，并分别创建模型、搜索及网页读取的 HTTP 客户端。客户端由运行时持有和关闭，业务适配器借用；创建组件不发送模型或搜索请求。配置或提示词无效时服务启动失败，已创建客户端会关闭。服务关闭时关闭客户端并丢弃进程内检查点。

对话流程由 `ConversationWorkflow` 分析意图并选择资料分支；`MaterialCollectionWorkflow` 只负责本轮附件的提炼及结果转换。两者在初始化时组装，分流和可组合来源的进一步调整尚未完成。

LangSmith 追踪默认关闭。启用时在本机 `.env` 或系统环境设置 `LANGSMITH_TRACING=true`、`LANGSMITH_API_KEY` 和已注册的 `LANGSMITH_AGENT_ID`，按工作区配置区域地址和环境。HTTP 请求内启用追踪，客户端隐藏输入输出；运行名称、元数据和异常可能仍包含运行信息，需在实际环境核查。关闭服务时尝试刷新追踪；token 数依赖模型供应商返回，真实平台显示尚未验证。


访问授权复用 POST /ppt-agent/v1/chat/stream，提交原 previous_task_id、当前 permission_id 与 message 选项。恢复原任务，不创建新任务。见[访问授权](../docs/调试/接口调试说明.md#访问授权)。

响应中的联网检索与外部文件操作问题包含 permission_scope，供浏览器保存长期许可。每次请求提交 access_permissions 快照，服务端直接匹配访问范围，不额外发起授权往返。未提供快照默认在联网或操作外部文件前询问，内置文本无需询问，外部文件执行尚未接入；手动回答仍检查问题编号。长期许可由浏览器保存，当前请求快照可能保存在内存检查点，不跨下一轮继承。
