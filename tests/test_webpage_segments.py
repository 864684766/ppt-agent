"""离线检查网页自然边界分段以及失败时已完成内容的保留。"""

import asyncio
from unittest.mock import AsyncMock

import pytest

from models.web.web_research_summary import WebPageExtraction, WebSummaryPoint
from workflows.web.web_research_workflow.page_extraction import PartialPageExtractionError, extract_page_chunks


@pytest.mark.asyncio
async def test_segments_preserve_text_boundaries_and_order():
    """段落、中文句子和超长内容都要覆盖，结果按原文顺序合并。"""
    paragraph = "申请条件为在本市就业，并连续缴纳社保满三年。"
    text = (paragraph * 80 + "\n\n" + paragraph * 80 + "\n" + "甲" * 3100)
    captured = []
    async def extract(*, question, page):
        # 用索引和正文模拟独立模型请求，记录输入供断言。
        captured.append(page)
        await asyncio.sleep(0)
        return WebPageExtraction(points=[WebSummaryPoint(
            content=str(page["segment_index"]), candidate_ids=[page["candidate_id"]])], follow_links=[])
    agent = AsyncMock()
    agent.extract_page.side_effect = extract
    concurrency = 3
    page = {"text": text, "links": [{"url": "https://example.org", "text": "文章"}]}
    result = await extract_page_chunks(web_agent=agent, extraction_concurrency=concurrency, question="提炼", candidate_id="page", page=page)
    captured.sort(key=lambda item: item["segment_index"])
    assert "".join(item["text"] for item in captured) == text
    assert all(len(item["text"]) <= 3000 for item in captured)
    assert captured[0]["text"].endswith(("。", "\n"))
    assert all(item["links"] == [] for item in captured[1:])
    assert [point.content for point in result.points] == [str(i) for i in range(1, len(captured) + 1)]


@pytest.mark.asyncio
async def test_partial_failure_keeps_completed_segments():
    """同批次一段失败，保留其他成功结果，后续批次不启动。"""
    async def extract(*, question, page):
        if page["segment_index"] == 2:
            raise TimeoutError("test")
        return WebPageExtraction(points=[WebSummaryPoint(
            content=str(page["segment_index"]), candidate_ids=["page"])], follow_links=[])
    agent = AsyncMock()
    agent.extract_page.side_effect = extract
    concurrency = 2
    with pytest.raises(PartialPageExtractionError) as error:
        await extract_page_chunks(web_agent=agent, extraction_concurrency=concurrency, question="提炼", candidate_id="page", page={"text": "甲" * 9001, "links": []})
    assert [point.content for point in error.value.extraction.points] == ["1"]
    assert agent.extract_page.await_count == 2


@pytest.mark.asyncio
async def test_next_segment_starts_before_slowest_finishes():
    """第一段较慢时，第二段完成后第三段应立即开始，同时保留原始顺序。"""
    slow_started, release_slow, third_started = asyncio.Event(), asyncio.Event(), asyncio.Event()
    async def extract(*, question, page):
        index = page["segment_index"]
        if index == 1:
            slow_started.set()
            await release_slow.wait()
        elif index == 2:
            await slow_started.wait()
        elif index == 3:
            third_started.set()
        return WebPageExtraction(points=[WebSummaryPoint(content=str(index), candidate_ids=["page"])], follow_links=[])
    agent = AsyncMock()
    agent.extract_page.side_effect = extract
    concurrency = 2
    task = asyncio.create_task(extract_page_chunks(web_agent=agent, extraction_concurrency=concurrency, 
        question="提炼", candidate_id="page", page={"text": "甲" * 9001, "links": []}))
    try:
        # 在慢任务释放前等待第三段启动，验证空闲位置会立即补充。
        await asyncio.wait_for(third_started.wait(), timeout=2)
        assert not task.done()
    finally:
        release_slow.set()
    result = await task
    assert [point.content for point in result.points] == ["1", "2", "3", "4"]


@pytest.mark.asyncio
async def test_cancel_cleans_up_running_segments():
    """调用方取消时，已经启动的分段都能收到取消，避免留下后台请求。"""
    started = asyncio.Event()
    cancelled = []
    async def extract(*, question, page):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(page["segment_index"])
    agent = AsyncMock()
    agent.extract_page.side_effect = extract
    concurrency = 2
    task = asyncio.create_task(extract_page_chunks(web_agent=agent, extraction_concurrency=concurrency, 
        question="提炼", candidate_id="page", page={"text": "甲" * 6001, "links": []}))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sorted(cancelled) == [1, 2]
