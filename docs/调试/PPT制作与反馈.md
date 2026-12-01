# PPT 制作、预览和反馈

本机服务的公共前缀为 `http://127.0.0.1:8000/ppt-agent/v1/presentations`。前端先选择模板，编辑大纲，再点击「构建 PPT」。制作任务显示实际阶段，有疑问时在任务提示区回答。预览页可下载当前版本，提交对象修改，或填写标题和正文追加一页。版本下拉框可切换同一工作区已生成的版本。

## Postman 联调

所有提交使用 raw / JSON。模板键从同服务 `GET /ppt-agent/v1/templates` 返回的 items 取得。将以下请求中的公司模板对象键替换为所选项的实际 object_key。

```json
{"template_key":"公司模板.pptx","outline":{"title":"学习安排","slides":[{"role":"content","title":"日程","bullets":[{"content":"上午阅读，下午练习。","point_ids":["p1"]}]}]}}
```

| 相对地址 | 方法 | 说明 |
|---|---|---|
| /tasks | POST | 用上述 JSON 提交已确认大纲。HTTP 202 返回 task_id。 |
| /tasks/{task_id} | GET | 返回 running、awaiting_user、completed、cancelled 或 failed。message 给出阶段或说明，成功返回 artifact_id 与实际 slide_count。 |
| /tasks/{task_id}/answer | POST | 正在询问时提交 {"instruction":"正文使用第4个参考页"}，继续同一任务。无待答问题为 409。 |
| /tasks/{task_id} | DELETE | 取消未完成任务，已完成任务保留结果。 |
| /{artifact_id}/preview | GET | 返回该版本的 PDF，在浏览器逐页阅读。未配置转换服务为 503，转换失败为 502。 |
| /{artifact_id}/download | GET | 下载相同编号的 PPTX。不存在的编号为 404。 |
| /{artifact_id}/feedback | POST | 如 {"instruction":"第2页正文改为18磅、颜色#123456"}。202 返回新任务，parent_id 指向本次选中的原版。 |
| /{artifact_id}/pages | POST | 如 {"title":"复盘","body":"回顾练习并记录问题。"}。202 返回新任务。标题必填，正文最多 1000 字，可留空。 |

缺少模板、内容页要点、空白标题或无效来源编号在提交时返回 422。模板不可读、模型失败等运行期错误见任务状态。同步兼容入口 POST 公共前缀使用相同制作流程，成功返回 201，遇到询问返回 409 及任务编号。聊天 task_id、制作 task_id、成品 artifact_id 用途各自独立。

## 文件与调用边界

单进程保存任务进度和待回答问题，浏览器工作区保存本轮版本列表。每次任务独占临时目录，通过结构检查后发布到 data/generated_presentations。后续修改始终从指定编号起步。取消后停止发布，正在执行的下载、转换或工作线程可能等待各自返回后才释放文件。模型、对象存储和转换的等待时间分别取 LLM_TIMEOUT_SECONDS、S3_TIMEOUT_SECONDS、GOTENBERG_TIMEOUT_SECONDS。任务等待用户回答期间可以取消。服务重启会清除任务状态。

制作 Agent 读取模板结构，按大纲确定参考页。ppt-master 导入模板、校验页面并导出成品。生成、追加和反馈修改均在交付前运行技能脚本 pptx_delivery_check.py，核对包内关系和实际页数。宿主保留 50 MiB 文件及 100 MiB 解压限额，技能给出的字体可移植性等提示允许交付。

断点可放在 presentation_routes.submit_build、ProductionJobs._run、PresentationAgent.build、PresentationAgent.feedback、PresentationAgent.append。日志中制作 task_id 可与请求和操作编号一起定位。

## 2026-11-30 开发侧验证

- 真实模板库、供应商模型及 Gotenberg。以公司模板生成两页学习安排，修改第 2 页正文为 18 磅深蓝色，追加复盘页得到 3 页。三次下载并解析文件，核对模板图片、文字、颜色与 PDF 页数。渲染抽查可见蓝色页眉及右上角公司徽标。
- Edge。仅回放聊天大纲输入，构建、转换、下载入口及追加操作使用真实服务。检查未选模板和空白页标题时的前端提示、编辑页标题、三视图切换及两个版本列表。
- WPS。通过 COM 只读打开最终 3 页 PPTX。当前机器 PowerPoint.Application 同样指向 WPS，微软 PowerPoint 的独立验证待有该程序的环境完成。
- 模型实测覆盖模板参考页选择和对象定位。工具执行顺序由运行时按模板结构及操作类型约束。动画、带复杂关联的媒体参考页、组合内部坐标变换以及所有模板的文字溢出，仍按实际文件逐案核对。

## 用可替换的大纲直接调试制作

编辑 tests/fixtures/presentation_build.json。template_key 填 ppt-demo 中的实际模板文件名，outline 可直接替换为聊天结果里的大纲对象。在项目根目录运行 `uv run --locked pytest -s tests/test_saved_outline_build.py`。测试模拟选页模型连接失败，直接运行模板检查、结构选页、PPTX 构建与成品检查，终端打印可打开的本次文件路径。也可将同一 JSON 作为 POST /ppt-agent/v1/presentations/tasks 的请求体，真实接口按对象存储的模板键读取。

制作失败或取消后可点击“重新制作”，沿用上次提交的参数创建新任务。查询连接中断时“重新查询”沿用原任务编号。选页模型连接或等待超时会记录 layout_connection_fallback，并按真实模板内页结构选择参考页。

制作选页按大纲逐页映射。封面固定模板第1页，结尾固定最后一页；LayoutChoice.references 为各正文页对应的模板实际页码列表，visual_pages 为可选的视觉核对候选。模型越界、格式错误或连接失败时按模板结构自动回退。

构建时自动补齐缺少的封面和尾页。密集正文每页最多四条短句，原始要点写入该页演讲者备注。放映文案使用独立水平文本框，并与中央模板装饰隔开。ProjectionCopy.pages 是供制作 Agent 使用的逐页短句列表。

预览页统一提交 POST /ppt-agent/v1/presentations/{artifact_id}/feedback，JSON 请求体可用 {"instruction":"增加一页周末复盘"}。任务成功后使用返回的 artifact_id 提交下一句，例如“把最后一页的标题改为每周回顾”。返回 awaiting_user 时向同一任务的 /answer 提交回答。生产入口通过技能工具发现、读取 ppt-master，导入所选模板、填充页面、检查并导出。

POST /ppt-agent/v1/chat/stream 沿用现有表单。例如发送 message=做一份健身PPT，检查 result.analysis.plan 的 source_mode=skill、skill_id=fitness-nutrition，以及 outline 和 summary_inputs 中的技能引用。只根据上传文件整理时走文件流程。技能分支使用本地说明指导内容创作。

预览渲染期间展示幻灯片加载占位。反馈意图只传页内文字摘要，遇到输出截断或等待超时后精简重试一次。编辑计划以最多 24 个目标为一批（每页背景也算一个目标），输出截断时仅二分当前批次。所有操作校验完毕后一次写入当前成品的副本。

从制作任务编号找到 request_id 后，可按 request_id 查看 revision_intent_start、revision_intent_recovery、revision_batch_start 和 revision_batch_length。输入字符数为本地计数。截断的 prompt_tokens、completion_tokens、reasoning_tokens 来自供应商，缺失显示 unknown。

模板文字排版为全角字形及粗体预留宽度，空间不足时使用较宽文本区。制作中的步骤说明使用渐变动画。按任务关联日志查询 ppt_master_step_failed 确认失败脚本，ppt_master_quality_error 包含输出页码及可识别的横向溢出百分比。

当前制作、追加与编辑通过 PptMasterRenderer 调用 ppt-master。检查模板和检查成品负责读取。RevisionIntent.pages 是目标页码列表（从 1 起，默认空），layout_only 默认 false。反馈优先定位用户引用的真实页，确认标题正文重叠且仅要求重排时直接计算位置，其他操作按目标页分批。

整份文字沿用模板统一排版时，RevisionIntent.template_typography（布尔值，默认 false）可路由至 ppt-master 批量处理。通过 feedback 提交，进度显示“按当前模板统一全篇文字排版”。该处理调整简单可编辑文本框的字号和垂直位置。

OutlineSlide.visual 可选，默认空。SlideVisual.kind 表示列表、编号列表、表格或 ppt-master 图表类型；data 是按技能 native-data.md 描述的数据。RevisionIntent.visual_kind 默认空，用于新增页或替换目标页。列表输入 items；表格输入 columns、rows；分类图使用 categories 和 series。散点图、组合图、股票图等可用原生 JSON 提供对应的专用字段。

## 制作确认与联网补充

制作前端通过 GET /ppt-agent/v1/presentations/tasks/{task_id}/events 订阅 SSE，task 事件携带完整 ProductionTask，空闲 15 秒发送心跳。初次连接与重连立即收到当前快照。进入 awaiting_user 或终态后关闭订阅。向同一任务 POST /ppt-agent/v1/presentations/tasks/{task_id}/answer，例如提交 `{"instruction":"你来搜索对应数据然后填充"}`，成功响应 running 后自动重新订阅。等待期间也可取消。
回复“你自己决定”允许模型选择标题、样式或统计口径。需查公开资料时复用配置的 search_web 和 fetch_webpage，每次确认最多查两轮，每轮最多读取三页。网页数据用于图表时将所用地址写入该页备注。检索失败或缺少所需数据时显示具体缺口。

## 三个页签的共享输入框

对话、大纲和预览共用一份输入草稿，可附一个 TXT、Markdown、PDF、Word、Excel 或 PPTX 参考文件。对话和大纲通过 /chat/stream 提交 message 和 file。预览修改当前成品时用 POST /ppt-agent/v1/presentations/{artifact_id}/feedback，制作等待确认时在任一页签用 POST /ppt-agent/v1/presentations/tasks/{task_id}/answer。两者均接受原 JSON instruction，带附件时使用 multipart/form-data，instruction 为非空文字，file 为单个文件。反馈返回 202，提交答复成功返回 200。验证失败时可替换附件后重新提交。

大纲页可新增内容页和页内要点，手动要点使用 manual: 加 UUID 作为标识。制作反馈按 LLM_TIMEOUT_SECONDS 等待每批模型响应；超时后进入等待确认，回复重试只处理当前批。运行中的阶段变化通过 SSE 推送。

指定页面的文字需与当前模板风格一致时，制作 Agent 可直接调用 ppt-master 调整目标页的简单文字框。对于标题与单行说明组合，存在合适的空白副标题位置时优先使用。

普通正文页按参考页文字框排版。汇总可通过 display、rows 表达编号步骤、列表、表格和同口径分类图。新增页要求搜集数据绘制统计图时，制作流程读取公开网页，以分类、数值、来源序号生成可编辑图表；来源网址写入备注。

大纲页支持删除内容页和单条要点。删除至空后可继续编辑，补齐内容后构建。模板原生形状的换行使用同一文字组件内的 tspan。

原生形状换行时首行写入 text，后续行以 tspan 的 x、dy 表示相对行距。规则命中时日志记录 invalid_paragraph_line_break，任务消息提供可定位的成品页码。

共享输入框以发送时的页签路由。预览页修改成品；对话和大纲页默认完善大纲。已有成品时通过 POST /ppt-agent/v1/presentations/{artifact_id}/message-intent 提交 message，由需求分析模型识别具体成品页编辑，再提交反馈或大纲请求。等待制作确认时优先提交 answer。

追加多页时，按反馈中的主题逐页准备正文或统计图，收齐后一次导出。明确指定新增总页数时先核对意图计划，再核验成品总页数。使用原四页日本旅行文稿验收时，第4页为介绍、第5页为城市指数图、第6页保留结束页。

已有成品时，大纲新增正文通过 POST /ppt-agent/v1/presentations/{artifact_id}/outline-pages 提交非空 OutlineSlide JSON 数组。响应为 202。订阅任务 events，完成态携带 artifact_id 和 appended_slides。成品反馈追加的页面也通过该字段同步到大纲。可核对正文、引用及图表数据。制作失败可重试，大纲编辑保留。

成品反馈示例「第5页用弧线模拟波纹」。导出后该页底缘有四条可编辑曲线。支持扩散弧线 ripple、平行波浪 wave。
