"""静态网页HTTP适配器：有限下载和 HTML 解码。"""

import logging

import re
import ssl
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx

from diagnostics.operation_logging import log_operation
from domain.web.webpage_reader_contract import WebpageReadError, WebpageSizeLimitError


logger = logging.getLogger(__name__)


class HttpWebpageReader:
    """借用外层HTTP连接，不读取.env，不执行JavaScript，不绕过访问限制。"""

    def __init__(
        self, *, client: httpx.AsyncClient, timeout_seconds: float = 20,
        max_download_bytes: int = 2_000_000,
    ) -> None:
        """保存读取限制；连接由外层关闭，重定向上限由外层client配置。

        timeout_seconds是HTTP各阶段等待秒数；max_download_bytes是解压后
        HTML或PDF字节上限，防止大文件或无限响应占满内存，不是正文字符数。
        """
        if not 0 < timeout_seconds <= 120:
            raise ValueError("网页读取超时必须大于0且不超过120秒。")
        if not 1024 <= max_download_bytes <= 10_000_000:
            raise ValueError("网页下载上限必须为1024至10000000字节。")
        self._client = client
        self._timeout_seconds = timeout_seconds
        self._max_download_bytes = max_download_bytes

    # 装饰器为本次外部访问记录开始、结束、耗时和失败位置；不改变返回的 HTML。
    # 括号中的名称是日志里的操作名，改为与 download 职责对应，便于按日志找到方法。
    @log_operation("web.HttpWebpageReader.download")
    async def download(self, *, url: str) -> tuple[str | bytes, str]:
        """下载 HTML 或 PDF；静态跳转最多跟随五次，失败抛网页读取异常。"""
        try:
            visited = set()
            for _ in range(6):
                if url in visited:
                    raise WebpageReadError("网页静态跳转形成循环，无法读取。")
                visited.add(url)
                body, final_url, header_encoding, media_type = await self._download(url)
                if body.startswith(b"%PDF-"):
                    return body, final_url
                if media_type not in {"text/html", "application/xhtml+xml"}:
                    raise WebpageReadError("目标不是可读取的HTML网页或PDF文件。")
                html = decode_html(body, header_encoding=header_encoding)
                # HTTP 3xx 已由客户端跟随；HTML 的 meta refresh 需要解析后再次请求。
                redirect = static_refresh_target(html, final_url)
                if redirect is None:
                    return html, final_url
                url = redirect
            raise WebpageReadError("网页静态跳转次数过多，无法读取。")
        except httpx.TimeoutException:
            raise WebpageReadError("网页读取超时，请稍后重试或选择其他来源。") from None
        except httpx.HTTPStatusError as error:
            logger.warning("event=upstream_status service=webpage http_status=%s", error.response.status_code)
            raise WebpageReadError(f"网页返回HTTP {error.response.status_code}，无法读取。") from None
        except httpx.TooManyRedirects:
            raise WebpageReadError("网页重定向次数过多，无法读取。") from None
        except httpx.ConnectError as error:
            # 遍历异常链区分TLS校验失败，不把底层原文或请求信息公开。
            cause: BaseException | None = error
            while cause is not None:
                if isinstance(cause, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(cause):
                    raise WebpageReadError("网页HTTPS证书校验失败，请检查证书、代理或网页TLS校验配置。") from None
                cause = cause.__cause__
            raise WebpageReadError("无法连接网页，请检查网络或选择其他来源。") from None
        except httpx.RequestError:
            raise WebpageReadError("无法连接网页，请检查网络或选择其他来源。") from None

    async def _download(self, url: str) -> tuple[bytes, str, str | None, str]:
        """流式下载 url，返回字节、最终地址、编码和媒体类型；超限抛网页读取错误。"""
        async with self._client.stream(
            "GET", url, timeout=self._timeout_seconds, follow_redirects=True,
            headers={"Accept": "text/html,application/xhtml+xml,application/pdf", "User-Agent": "PptAgent/0.1"},
        ) as response:
            response.raise_for_status()
            media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            # 一些站点用通用下载类型发送PDF，完整下载后仍以文件头判别真实内容。
            if media_type not in {"text/html", "application/xhtml+xml", "application/pdf", "application/x-pdf",
                                  "application/octet-stream", "binary/octet-stream", "application/download"}:
                raise WebpageReadError("目标不是可读取的HTML网页或PDF文件。")
            # aiter_bytes返回解压后的数据；达到限制立即停止，退出上下文关闭响应。
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > self._max_download_bytes:
                    raise WebpageSizeLimitError("网页超过下载字节上限，已跳过。")
                body.extend(chunk)
            final_url = str(response.url)
            header_encoding = response.charset_encoding
        return bytes(body), final_url, header_encoding, media_type


class _RefreshParser(HTMLParser):
    """寻找 HTML 声明的自动跳转，不执行脚本或点击普通链接。"""

    def __init__(self) -> None:
        """创建解析器；target 保存首次发现的跳转原始地址。"""
        super().__init__(convert_charrefs=True)
        self.target: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """只解析 meta refresh 的 URL；attrs 是 HTML 标签的属性列表。"""
        values = dict(attrs)
        if tag.lower() == "meta" and (values.get("http-equiv") or "").lower() == "refresh":
            match = re.match(r"\s*\d+(?:\.\d+)?\s*;\s*url\s*=\s*(.+?)\s*$", values.get("content") or "", re.I)
            if match and self.target is None:
                self.target = match.group(1).strip().strip("\"'")


def static_refresh_target(html: str, base_url: str) -> str | None:
    """从 html 提取跳转目标，以 base_url 解析相对地址；无目标返回 None，非法目标报错。"""
    parser = _RefreshParser()
    parser.feed(html)
    parser.close()
    if not parser.target:
        return None
    target = urljoin(base_url, parser.target)
    parts = urlsplit(target)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        raise WebpageReadError("网页静态跳转地址不受支持。")
    return target


def decode_html(body: bytes, *, header_encoding: str | None) -> str:
    """优先HTTP编码，其次HTML声明，最后UTF-8；兼容常见中文GBK网页。

    不对整个页面做复杂编码猜测。遇到不可解码字符用替换字符保留其他内容。
    """
    declaration = re.search(br'charset\s*=\s*[\x22\x27]?\s*([a-zA-Z0-9_-]+)', body[:8192], re.I)
    encoding = header_encoding or (declaration.group(1).decode("ascii") if declaration else "utf-8-sig")
    if encoding.lower() in {"gb2312", "gbk"}:
        encoding = "gb18030"
    try:
        return body.decode(encoding, errors="replace")
    except LookupError:
        # 网页声明了未知编码，记录降级发生，不将网页内容或编码原文写入日志。
        logger.debug("event=webpage_encoding_fallback encoding=utf-8")
        return body.decode("utf-8", errors="replace")
