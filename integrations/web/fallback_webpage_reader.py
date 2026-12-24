"""仅在HTTP明确需要备用读取时调用浏览器，不改变工具返回契约。"""

import asyncio
import logging
from datetime import datetime, timezone

from trafilatura import extract

from domain.web.webpage_reader_contract import WebpageReadError, WebpageSizeLimitError, WebContentDownloader
from domain.documents.document_reader_contract import DocumentReader, DocumentReadError
from integrations.documents.pdf_document_reader import PdfDocumentReader
from integrations.web.html_link_extractor import HtmlLinkExtractor
from models.documents.document_content import DocumentReadLimits
from models.web.webpage_content import WebpageContent

logger = logging.getLogger(__name__)


class FallbackWebpageReader:
    """依次使用HTTP和浏览器读取器；依赖及资源生命周期由调用方管理。"""

    def __init__(self, *, primary: WebContentDownloader, browser: WebContentDownloader,
                 pdf_reader: DocumentReader | None = None, pdf_limits: DocumentReadLimits | None = None) -> None:
        """保存读取依赖，不发请求或解析文件。

        primary 和 browser 由调用方注入，分别负责首选和备用下载。
        pdf_reader 负责解析PDF，pdf_limits 限制读取规模；省略时只读取
        PDF文字层，不执行OCR。依赖及连接的生命周期由调用方管理。
        """
        self._primary = primary
        self._browser = browser
        self._pdf_reader = pdf_reader or PdfDocumentReader()
        self._pdf_limits = pdf_limits or DocumentReadLimits()

    async def read(self, *, url: str) -> WebpageContent:
        """下载网页或PDF；HTTP失败尝试Edge，返回统一网页内容，失败抛WebpageReadError。"""
        try:
            downloaded, final_url = await self._primary.download(url=url)
        except WebpageSizeLimitError:
            # 网页已超过读取预算，直接交给工作流跳过；不再启动浏览器重复下载。
            logger.warning("event=webpage_size_limit")
            raise
        except WebpageReadError:
            # 只处理预期的网页读取错误；取消和程序错误继续向上传播。
            logger.info("event=webpage_browser_fallback")
            downloaded, final_url = await self._browser.download(url=url)

        # 字节表示PDF，交给现有文档读取器；其解析和可选OCR均在线程中执行。
        if isinstance(downloaded, bytes):
            try:
                document = await asyncio.to_thread(self._pdf_reader.read, content=downloaded, limits=self._pdf_limits)
            except DocumentReadError as error:
                raise WebpageReadError(str(error)) from None
            if document.pages_without_text:
                logger.warning("event=webpage_pdf_missing_text page_count=%d", len(document.pages_without_text))
            text = "\n\n".join(block.text for block in document.blocks)
            if not text.strip():
                raise WebpageReadError("PDF没有可读取的文字，请检查文件是否为扫描件或OCR是否可用。")
            return WebpageContent(final_url=final_url, title="", text=text,
                                  fetched_at=datetime.now(timezone.utc).isoformat())
        # 两条下载路径在这里汇合；同步解析放在线程中，避免大页面阻塞其他异步请求。
        return await asyncio.to_thread(extract_webpage_content, downloaded, final_url)


def extract_webpage_content(html: str, final_url: str) -> WebpageContent:
    """从同一份 HTML 提取正文、页面标题和链接；final_url 用于解析相对链接。"""
    metadata = HtmlLinkExtractor(final_url)
    metadata.feed(html)
    metadata.close()
    # 保留政策表格，优先提取正文。栏目没有正文时保留空串和链接，由工作流判断是否跟进。
    # 显式导航区域从正文中排除；此前已从原始 HTML 收集链接，栏目入口仍可跟进。
    text = extract(html, url=final_url, favor_precision=True, include_tables=True, include_comments=False,
                   prune_xpath="//nav | //*[@role='navigation']") or ""
    logger.info("event=webpage_result text_chars=%d link_count=%d", len(text), len(metadata.links))
    return WebpageContent(final_url=final_url, title=" ".join("".join(metadata.title_parts).split()),
                          text=text, links=tuple(metadata.links), fetched_at=datetime.now(timezone.utc).isoformat())
