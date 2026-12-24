# 第五个工具：fetch_webpage

日期：2026-11-03。状态：独立实现完成；工具JSON定义检查和真实搜索→网页读取集成验证2项通过。没有模拟数据，不调用真实模型；没有新增依赖。

## 运行与断点

在已有 .env 中配置 Tavily 搜索地址和搜索超时；网页读取新增配置如下：

```dotenv
WEBPAGE_TIMEOUT_SECONDS=20
WEBPAGE_MAX_DOWNLOAD_BYTES=2000000
WEBPAGE_TLS_VERIFY=true
```

系统环境优先于.env，缺失时使用Settings默认值。前者是网页HTTP各阶段等待超时秒数，范围(0,120]；WEBPAGE_MAX_DOWNLOAD_BYTES是解压后HTML或PDF下载字节上限，范围1024至10000000，超限报错。它们不是任务总时限，也不是工具max_chars。不修改用户已有.env，不需要额外API密钥。

```powershell
uv run --locked --no-sync python -m pytest tests/test_webpage_pdf_redirect.py tests/test_webpage_read_pipeline.py -s -q
```

PyCharm 可运行 tests/test_webpage_pdf_redirect.py 并加 -s，在工具 ainvoke 调用处断点。离线测试打印工具定义、参数和结果，覆盖 HTTP 跳转、静态 HTML 跳转、PDF 正文、扫描页 OCR 接线、循环、损坏与下载超限。

真实集成验证使用 Settings 和网页工具组装，Tavily 搜索返回的三个网页均成功读取，返回正文分别为 4608、6020、5004 字符。另通过 W3C 的公开 PDF 验证，HTTPS 和 HTTP 自动跳转至 HTTPS 均返回 14 字符“Dummy PDF file”。这不代表所有 PDF 均可读取。另以生成的图片型 PDF 和真实本地 OCR 验证英文文字识别成功；复杂扫描件效果尚未验证。

## 工具输入

| 字段 | 含义 |
| --- | --- |
| url | 必填完整HTTP/HTTPS地址，1–4096字符，通常来自search_web的items[].url；不是candidate_id/source_id或本地路径，不接受带账号密码的URL |
| max_chars | 返回文本最多Unicode字符数，100–50000，默认12000，不是字节数或token数 |

## 工具返回

| 字段 | 含义 |
| --- | --- |
| requested_url | 去首尾空白后的输入网页地址 |
| final_url | HTTP或静态HTML跳转后的实际读取地址 |
| title | HTML title，可为空；PDF目前为空，不保证与搜索标题一致 |
| text | HTML提取的正文或PDF文字/OCR结果，最多max_chars，不是搜索摘要 |
| returned_chars | 本次text字符数 |
| extracted_chars | 未按max_chars截断前的提取文本字符数 |
| truncated | 是否由于max_chars截断，不保证网页内容本身完整；目前不自动续读 |
| fetched_at | 抓取完成的UTC ISO 8601时间，不是网页发布日期 |

字段说明同时维护在模型及工具description中；TypedDict不自动校验输出。

## 范围、资源和失败处理

HTTP 优先获取 HTML 或 PDF，HTTP 读取失败时尝试禁用脚本的 Edge。HTML 用 Trafilatura 提取正文并采集标题与链接。HTTP 返回的 PDF 复用附件的 PDF 读取器，先读文字层，无文字页使用本地 OCR。

适配器检查HTTP状态和Content-Type，跟随重定向，下载时按解压后字节数限制。测试宿主设置max_redirects=5；其他调用方同样负责配置连接。超时、HTTP错误、连接失败、重定向过多、非HTML/PDF、超限或无法读取的PDF返回明确工具错误；没有正文的HTML仍可能提供静态链接，不暴露响应原文。不捕获取消异常。TLS通过WEBPAGE_TLS_VERIFY统一配置：默认true，false为所有目标网站跳过证书身份校验的兼容模式。当前本机.env按用户要求设为false，不维护域名名单。连接由create_webpage_http_client创建，最多5次重定向。证书模式不保证能访问登录、验证码、动态页面或被拒绝的网站；服务端身份无法验证的风险仍存在。证书校验失败单独提示，工具不会自行改变配置。

连接由外层async with创建关闭，搜索和网页读取共用连接池。读取业务只依赖小型Protocol和标准库数据结构，不依赖HTTP库、Settings或LangChain。业务负责参数与字符截断；HTTP适配器负责网络，HTML解析器只负责文本提取，工具薄入口选择公开字段。

HTTP 客户端跟随3xx跳转，静态 meta refresh 最多跟随五次并检查循环。脚本跳转、需要登录或验证码的页面不保证可读，网页 JavaScript 与 Service Worker 仍禁用。PDF没有提取链接和页码，部分页无法识别仅记日志，公开结果不含缺页信息。当前面向Windows本机可信调用，URL校验不等于内网访问隔离。

本次不登记、不持久化、不创建source_id/版本/正文块，没有新增Store。以后接入项目资料登记模块后，才可供read_material读取；不把此次工具返回当成登记成功。

## 文件导航

| 文件 | 职责 |
| --- | --- |
| models/web/fetch_webpage_contract.py | 模型可见输入与公开输出 |
| models/web/webpage_content.py | 适配器内容与业务读取结果，标准库dataclass |
| domain/web/webpage_reader_contract.py | 可替换读取协议与安全异常 |
| domain/web/webpage_reader.py | URL、字符范围校验与文本截断 |
| integrations/web/webpage_http_client.py | 通用TLS策略和HTTP连接创建，外层负责关闭 |
| integrations/web/http_webpage_reader.py | HTTP读取、静态跳转、下载限制、编码处理 |
| integrations/documents/pdf_document_reader.py | PDF文字提取与注入的OCR回退 |
| integrations/web/fallback_webpage_reader.py | 按内容类型统一组织HTML或PDF正文 |
| integrations/web/html_link_extractor.py | 静态HTML的标题及链接 |
| tools/web/fetch_webpage_tool.py | LangChain工具入口 |
| tests/test_webpage_pdf_redirect.py | PDF、跳转及工具JSON离线验证 |

## 后续调优

用户确认暂时保留当前完整下载HTML、提取文本后截断的实现。这里是每次调用下载一次，不是同一URL自动缓存；再次调用仍会下载。分块接收网络响应不等于分段正文读取。正文快照缓存与续读、下载中判断提前停止的需求记录在[OPT-002](../../optimization/网页分段读取与提前停止.md)，尚未实现。

参见[调优目录](../../optimization/README.md)及[搜索与网页读取效率对比](../../optimization/搜索与网页读取效率对比.md)。当前单次读取不是并发性能实验，不预先断言哪种方案更快。
