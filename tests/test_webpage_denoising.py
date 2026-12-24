"""用同一页 HTML 在断点中对照两种正文提取结果。"""

import asyncio
import pytest
from trafilatura import extract, fetch_url

from config.settings import Settings
from domain.web.webpage_reader_contract import WebpageReadError
from integrations.web.fallback_webpage_reader import FallbackWebpageReader
from integrations.web.browser_webpage_reader import BrowserWebpageReader
from integrations.web.http_webpage_reader import HttpWebpageReader
from integrations.web.webpage_http_client import create_webpage_http_client

# 修改这一处即可让下载对照和正文提取对照使用同一个样本。
SAMPLE_URL = "https://www.ali213.net/zhuanti/nobu/"


@pytest.mark.network
@pytest.mark.asyncio
async def test_webpage_denoising() -> None:
    """改动 url 即可换样本。下载失败时显示项目的网页读取错误。"""
    url = SAMPLE_URL
    settings = Settings()
    # 与服务共用 HTTP 客户端、下载限制及编码处理，让两个提取器读取同一份原文。
    async with create_webpage_http_client(verify_tls=settings.webpage_tls_verify) as client:
        reader = HttpWebpageReader(client=client, timeout_seconds=settings.webpage_timeout_seconds,
                                   max_download_bytes=settings.webpage_max_download_bytes)
        # 通过正式读取入口验证 Trafilatura，断点可检查正文、标题及栏目链接。
        page = await FallbackWebpageReader(primary=reader, browser=BrowserWebpageReader(
            timeout_seconds=settings.webpage_timeout_seconds,
            max_download_bytes=settings.webpage_max_download_bytes)).read(url=url)
    print(f"标题 {page.title}，正文 {len(page.text)} 字，链接 {len(page.links)} 条")
    assert page.text, "该样本未取得正文。"


@pytest.mark.network
@pytest.mark.asyncio
async def test_fetch_url_download() -> None:
    """两个客户端分别下载 SAMPLE_URL，在断点比较原始 HTML 和使用相同规则提取的正文。"""
    settings = Settings()
    project_html = None
    final_url = SAMPLE_URL
    async with create_webpage_http_client(verify_tls=settings.webpage_tls_verify) as client:
        reader = HttpWebpageReader(client=client, timeout_seconds=settings.webpage_timeout_seconds,
                                   max_download_bytes=settings.webpage_max_download_bytes)
        try:
            project_html, final_url = await reader.read_html(url=SAMPLE_URL)
        except WebpageReadError as error:
            # 一方读取失败仍运行另一方，方便对比同一个网址的访问结果。
            print(f"项目下载失败：{error}")

    # fetch_url 是同步下载函数，放到线程执行；普通下载失败时返回 None。
    fetched_html = await asyncio.to_thread(fetch_url, SAMPLE_URL)
    project_text = extract(project_html, url=final_url, include_comments=False) if project_html else None
    fetched_text = extract(fetched_html, url=SAMPLE_URL, include_comments=False) if fetched_html else None

    # 在此打断点：先比较两份 HTML，再检查两份正文是否都包含目标文章。
    print(f"项目 / fetch_url：HTML 字符 {len(project_html or '')} / {len(fetched_html or '')}，"
          f"正文字符 {len(project_text or '')} / {len(fetched_text or '')}，"
          f"正文一致：{bool(project_text and project_text == fetched_text)}")
    assert project_text and fetched_text, "至少一种下载方式没有取得可提取的正文。"
