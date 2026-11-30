# 外部接入模块导航

`integrations/`存放连接外部SDK、网络服务和本地文件格式的具体实现。
按接入能力分类，不按“用了哪个框架”分类；例如使用LangChain的模板视觉分析仍放在templates。

| 目录 | 职责 | 当前文件 |
| --- | --- | --- |
| llm/ | 共用模型构造及聊天SDK适配 | langchain_model_factory.py、langchain_chat_client.py |
| web/ | 搜索引擎、HTTP网页读取和HTML提取 | searxng/searxng_search_client.py、tavily/tavily_search_client.py、webpage_http_client.py、http_webpage_reader.py、browser_webpage_reader.py、fallback_webpage_reader.py、html_text_extractor.py |
| skills/ | 本地技能介绍扫描、头部解析和完整读取 | local_skill_catalog.py、local_skill_reader.py、skill_header_reader.py、skill_metadata_parser.py |
| storage/ | RustFS/S3只读模板目录及字节下载 | s3_template_catalog.py、s3_template_file_reader.py |
| ocr/ | 公共单张图片本地OCR，与PDF/Word/PPT解耦 | rapidocr_text_recognizer.py、ocr_image_decoder.py |
| documents/ | 各格式内存正文读取及PDFium共享锁 | text/pdf/docx/xlsx/pptx_document_reader.py、document_reader_registry.py、pdfium_runtime.py |
| templates/ | PPTX结构解析和页面视觉模型适配 | local_template_inspector.py、pptx_shape_extractor.py、langchain_template_vision.py、gotenberg_converter.py、pdfium_page_renderer.py |

## 如何选择位置

- 需要创建LangChain模型，使用`integrations.llm.langchain_model_factory.create_langchain_model`；不要在其他目录重复写ChatOpenAI构造。
- 操作模板文件或分析PPT页面图片，查看templates；模型名称、连接参数由外层决定。
- 连接搜索服务或读取网页，查看web；资料如何筛选和形成大纲不放在这里。
- 扫描或读取SKILL.md，查看skills；不在技能发现时分析依赖或运行脚本。

domain定义业务协议，models定义数据结构，tools封装模型可选工具，api处理HTTP。
这些职责不因为增加子文件夹而移动进integrations。当前没有MCP/Harness适配实现，
不提前建空目录；等实际接入时再按职责增加。

## 导入和资源归属

直接从具体模块导入，例如：

```python
from integrations.llm.langchain_model_factory import create_langchain_model
from integrations.templates.langchain_template_vision import LangChainTemplateVisionAnalyzer
```

各级`__init__.py`仅说明包职责，不批量导出类或初始化模型，不保留旧路径的转发文件。
调用方仍负责配置组装及HTTP资源关闭；业务协议和数据模型不反向依赖此目录。
包移动后`logging.getLogger(__name__)`的日志来源会包含新的子包路径，日志输出配置不变。

2026-11-05：仅调整模块位置、导入、代码注释中的路径及关联文档；无依赖、配置、公开字段或业务行为变化。

GotenbergPdfConverter为PPTX转PDF具体适配器，返回PDF字节；协议位于domain/templates/presentation_pdf_converter_contract.py。真实配置、磁盘读写和HTTP资源生命周期在外层组装。详见[转换调试说明](../docs/调试/Gotenberg转换调试说明.md)。

PdfiumPageRenderer是本地同步PDF页面渲染器，输出PNG字节及PDF页码。它不启动Gotenberg、不调用模型；PDFium通过模块锁串行访问，调用方负责异步线程桥接和文件读写。详见[PDF页面图片调试说明](../docs/调试/PDF页面图片调试说明.md)。

## 诊断日志（2026-11-05）

各外部操作通过diagnostics/operation_logging.py记录生命周期、耗时及安全异常位置；摘要只记录数量/状态，不记录用户正文或原始SDK异常。PDF逐页细节为DEBUG。日志初始化仍在应用/pytest/脚本入口，适配器不读取日志配置。详见[日志说明](../docs/调试/日志使用说明.md)。

## 文档正文读取（2026-11-05）

各读取器实现domain/documents/document_reader_contract.py的DocumentReader协议：read(content=bytes, limits=DocumentReadLimits)返回DocumentContent。
注册表只构造无状态读取器，不读配置或文件。API外层选择格式、验证内容并用线程调用；读取器关闭自己创建的文档、工作簿和原生句柄。
PDF正文与模板PDF图片渲染共享documents/pdfium_runtime.py的PDFIUM_LOCK，避免同进程并发使用PDFium。
DOCX使用python-docx1.2.0；XLSX使用openpyxl3.1.5；PPTX/python-pptx、PDF/PDFium沿用锁定版本。
不执行宏、公式、OCR、模型调用或模板角色判断；具体能力边界见[对话附件读取说明](../docs/调试/对话附件读取调试说明.md)。

## RustFS/S3模板目录（2026-11-06）

S3TemplateCatalog接收外层创建的SDK client及固定bucket，实现TemplateResourceCatalog协议；不读取Settings、不创建连接、不依赖HTTP。
ListObjectsV2单页后按.pptx过滤，保留分页与完整object_key，不下载/上传/删除，不构造公共URL。API组装层负责closing(client)；同步操作在工作线程执行。
boto3==1.43.125及关联约束已锁定实装。凭据仅本机.env配置，SDK DEBUG抑制。匿名访问ppts曾返回403，后续用户已成功列举和读取；见[调试说明](../docs/调试/模板资源列表调试说明.md)。

## OSS模板字节读取（2026-11-06）

S3TemplateFileReader实现TemplateFileReader协议，接收宿主client/bucket及object_key/max_bytes，返回真实bytes。
对get_object.Body使用closing；ContentLength预检查与流式实际下载上限同时执行，失败/超限也关闭流。SDK客户端仍由api/templates/template_resource_dependencies.py的open_template_storage_client管理，目录与下载复用连接组装。
不解析文件或返回HTTP，不写磁盘/Store；API模板处理取得字节后复用已有PPTX校验和读取器。未增加外部依赖。
独立模块测试tests/test_s3_template_file_reader.py（SDK Stubber，非HTTP测试）覆盖读取、关闭、实际超限和不存在；真实chat已从OSS读取公司/暑期两份模板。

## 公共图片OCR（2026-11-06）

RapidOcrTextRecognizer实现ImageTextRecognizer协议，接收图片字节，返回models/ocr中的文字区域、位置及置信分。模型目录由宿主注入，本地模型预先准备，不读取.env、不自动下载或保存图片。实例内复用引擎并加锁，异步线程桥接由调用方负责。ocr_image_decoder仅负责图片格式、限额、方向及透明背景处理。
rapidocr3.10.0/onnxruntime1.31.1已锁定实装，Windows真实图片验证通过；当前chat中的PDF无文字页已接入OCR，混合页面图片尚未识别。详见[OCR模块调试说明](../docs/调试/OCR模块调试说明.md)。

## PDF OCR组合（2026-11-06）

PdfDocumentReader可注入ImageTextRecognizer/PdfPageRenderer，API按PDF格式组装。原生文字提取释放PDFium锁后，再逐页渲染无文字页并OCR，继续正文限额。每次请求复用一个OCR实例，非PDF不受影响；未实现同页混合图片识别或全局模型缓存。当前行为以[PDF OCR说明](../docs/调试/PDF文字与OCR调试说明.md)为准，此前未OCR是历史状态。

## PPTX产物检查（2026-11-06）

LocalPresentationChecker放templates/以复用现有PPT接入分组；协议位于domain/presentations，数据位于models/presentations。宿主注入编号/路径及页数、大小要求，检查器有界读取并直接复用validate_office_package，再读取实际页数和文字存在性，不创建模型、渲染或OCR。对不合格文件返回规则报告，不可读取/未登记报安全执行错误。详见[检查工具说明](../docs/调试/check_presentation调试说明.md)。

`templates/local_template_completer.py`：按计划复制原模板参考页及支持的图形、文字、图片并另存；目标总页数8至12。`template_slide_copy.py`负责复制和重映射图片关联；不自动设计页面，复杂关联会拒绝。字段和测试见 `docs/调试/complete_template调试说明.md`。

`templates/local_template_page_creator.py`：按输入方案创建可编辑文字框和矩形。`template_file_operations.py`供补全和页面创建共用PPTX限量读取、包校验和另存；不会自动连接Agent或登记输出文件。

`templates/local_presentation_builder.py`：复用模板加载、页面复制和另存，按已确认计划输出成品页；`presentation_text_writer.py`递归定位页面文字框。该功能不调用成品检查或验证内容真实性；复杂资源、视觉及示例文字限制见 `docs/调试/build_presentation调试说明.md`。

`presentations/`分类存放成品内容绘制模块，`presentation_element_dispatcher.py`按type分发文字、图片、视频、音频、图表、表格和列表；媒体字节按宿主编号注入，不允许模型传任意路径。表格及列表绘制由build_presentation复用，已移除独立工具。

`presentation_chart_drawing.py`负责创建原生图表及数据；`presentation_chart_axis_style.py`负责坐标轴/刻度/网格线，`presentation_chart_display_style.py`负责标题/图例/标签/字体。仅支持契约列出的样式，未提供的项保留Office默认值。

## 模块内部职责整理（2026-11-24）

网页读取分别负责受限下载、HTML解析和错误映射；搜索适配器逐条转换结果。模板检查区分包校验与实际页面检查，模板结构按母版版式和真实页面分别提取；PDF OCR按页识别，调用方仍负责原生PDF资源和锁的生命周期。图表轴样式按轴线、刻度标签、数值范围和网格线分组。工具输入输出和资源归属不因内部拆分改变。

`llm/reasoning_stream_handler.py` 从LangChain模型流回调的标准reasoning内容块提取文本；不处理供应商私有字段，不记录推理内容；reasoning_compatible_chat.py负责将兼容代理的reasoning_content转换为标准块，依赖锁定版LangChain内部转换钩子，升级时需真实验证。是否向SSE展示由宿主配置。

DOC读取通过DocDocumentReader调用注入的Gotenberg服务转为PDF，再复用PDF解析器；转换页码可能变化，服务及HTTP资源各调用独立管理。

## 浏览器网页备用读取（2026-11-27）

HTTP返回401、403或正文为空时，FallbackWebpageReader可调用BrowserWebpageReader；采用Playwright 1.65.2与本机Microsoft Edge，无界面独立会话，不读取用户Cookie。浏览器每次读取后关闭，运行于独立线程；等待取消后线程可继续至超时。浏览器渲染HTML完成后才检查大小，无法限制页面加载期间的网络流量。普通HTTP成功但正文质量差、验证码或登录页面可能无法自动识别；返回内容仍需核对。需本机安装Edge；不可用时返回读取错误。

## 网页搜索供应商（2026-11-27）

Tavily与SearXNG分别位于web/tavily和web/searxng，均实现WebSearchClient；宿主按配置选择一个，不自动切换。Tavily使用现有httpx访问官方search接口，basic搜索，不请求answer或raw_content；密钥仅由外层注入并置于请求头。返回的content仅作为候选摘要，正文仍由网页读取器获取。

presentations/outline_compiler.py 将确认的大纲写为可编辑 PPTX，模板母版及版式来自选中对象或内置模板。

制作工作区已接通异步提交、澄清、取消、逐版本预览下载、对象反馈和追加页。ProductionTask 的 task_id 标识制作任务，status 和 message 给出实际状态，parent_id 指明反馈所基于的产物，artifact_id 和 slide_count 在成功后填写。FeedbackRequest.instruction 接收自然语言。AppendPageRequest.title、body 接收追加页标题和正文。LayoutChoice 与 FeedbackPlan/ObjectEdit 是制作 Agent 内部模型契约，作用域为本次已登记模板或成品。具体字段和复现方法见 docs/调试/PPT制作与反馈.md。

presentations/ppt_master_renderer.py 通过项目技能工具发现和读取 ppt-master，调用其模板导入、逐页 SVG 检查与原生 PPTX 导出脚本。
