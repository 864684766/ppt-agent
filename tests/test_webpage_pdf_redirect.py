"""离线验证 fetch_webpage 的 PDF 与无需脚本的跳转。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from langchain_core.tools import ToolException
from langchain_core.utils.function_calling import convert_to_openai_tool

from integrations.web.fallback_webpage_reader import FallbackWebpageReader
from integrations.web.http_webpage_reader import HttpWebpageReader
from integrations.documents.pdf_document_reader import PdfDocumentReader
from tools.web.fetch_webpage_tool import create_fetch_webpage_tool


def test_fetch_tool_definition():
    """打印模型可用的工具定义，确认参数与PDF能力均进入工具说明。"""
    import json
    tool = create_fetch_webpage_tool(reader=AsyncMock())
    schema = convert_to_openai_tool(tool)
    print(json.dumps(schema, ensure_ascii=False, indent=2))
    assert "PDF" in schema["function"]["description"]
    assert "PDF" in schema["function"]["parameters"]["properties"]["url"]["description"]


def _text_pdf() -> bytes:
    """创建单页文字PDF，供离线测试真实解析；不读取本机文件或依赖外部服务。"""
    stream = b"BT /F1 16 Tf 40 100 Td (Hello PDF article) Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
    ]
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = []
    for index, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf.extend(f"{index} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref = len(pdf)
    pdf.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        pdf.extend(f"{offset:010} 00000 n \n".encode())
    pdf.extend(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(pdf)


@pytest.mark.asyncio
async def test_http_and_static_redirects_reach_pdf():
    """HTTP跳转和相对meta跳转后读取真正PDF，返回最终地址与正文。"""
    def respond(request):
        if request.url.path == "/start":
            return httpx.Response(302, headers={"location": "/middle"})
        if request.url.path == "/middle":
            return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"},
                                  text='<meta http-equiv="refresh" content="0; url=/document">')
        return httpx.Response(200, headers={"content-type": "application/pdf"}, content=_text_pdf())

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        browser = AsyncMock()
        reader = FallbackWebpageReader(primary=HttpWebpageReader(client=client), browser=browser)
        result = await create_fetch_webpage_tool(reader=reader).ainvoke({"url": "https://example.org/start"})
        print("调用参数", {"url": "https://example.org/start"}, "返回值", result)
    assert result["requested_url"] == "https://example.org/start"
    assert result["final_url"] == "https://example.org/document"
    assert "Hello PDF article" in result["text"]
    assert result["links"] == []
    browser.download.assert_not_awaited()


@pytest.mark.asyncio
async def test_static_redirect_cycle_fails_without_returning_intermediate_page():
    """静态跳转循环失败时继续使用已有浏览器降级，不返回中转页面内容。"""
    def respond(request):
        return httpx.Response(200, headers={"content-type": "text/html"},
                              text='<meta http-equiv="refresh" content="0;url=/start">')

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        browser = AsyncMock()
        from domain.web.webpage_reader_contract import WebpageReadError
        browser.download.side_effect = WebpageReadError("浏览器跳转失败")
        tool = create_fetch_webpage_tool(reader=FallbackWebpageReader(
            primary=HttpWebpageReader(client=client), browser=browser))
        with pytest.raises(ToolException, match="浏览器跳转失败"):
            await tool.ainvoke({"url": "https://example.org/start"})


@pytest.mark.asyncio
async def test_pdf_size_limit_skips_browser():
    """PDF超过下载上限时直接跳过，不启动浏览器重复读取。"""
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, headers={"content-type": "application/pdf"},
                                       content=b"%PDF-" + b"x" * 1024))) as client:
        browser = AsyncMock()
        tool = create_fetch_webpage_tool(reader=FallbackWebpageReader(
            primary=HttpWebpageReader(client=client, max_download_bytes=1024), browser=browser))
        with pytest.raises(ToolException, match="上限"):
            await tool.ainvoke({"url": "https://example.org/large.pdf"})
    browser.download.assert_not_awaited()


@pytest.mark.asyncio
async def test_invalid_pdf_is_reported():
    """PDF媒体类型和文件头不代表PDF可读，损坏文件应返回读取错误。"""
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, headers={"content-type": "application/pdf"},
                                       content=b"%PDF-invalid"))) as client:
        browser = AsyncMock()
        tool = create_fetch_webpage_tool(reader=FallbackWebpageReader(
            primary=HttpWebpageReader(client=client), browser=browser))
        with pytest.raises(ToolException, match="PDF无法读取"):
            await tool.ainvoke({"url": "https://example.org/broken.pdf"})
    browser.download.assert_not_awaited()


@pytest.mark.asyncio
async def test_scanned_pdf_uses_injected_ocr():
    """无文字页经注入的渲染和识别器处理，并把识别文字交给工具。"""
    blank_pdf = _text_pdf().replace(b"Hello PDF article", b" " * len(b"Hello PDF article"))
    renderer = Mock()
    renderer.render.return_value = SimpleNamespace(images=[SimpleNamespace(page_number=1, png_bytes=b"page")])
    recognizer = Mock()
    recognizer.recognize.return_value = SimpleNamespace(text="识别后的扫描页正文")
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, headers={"content-type": "application/pdf"}, content=blank_pdf))) as client:
        reader = FallbackWebpageReader(primary=HttpWebpageReader(client=client), browser=AsyncMock(),
                                       pdf_reader=PdfDocumentReader(recognizer=recognizer, renderer=renderer))
        result = await create_fetch_webpage_tool(reader=reader).ainvoke({"url": "https://example.org/scanned.pdf"})
    assert result["text"] == "识别后的扫描页正文"
    recognizer.recognize.assert_called_once_with(image_bytes=b"page")
