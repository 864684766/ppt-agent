"""离线验证同一提取入口、浏览器触发条件与栏目链接。"""

from unittest.mock import AsyncMock

import pytest

from domain.web.webpage_reader_contract import WebpageReadError, WebpageSizeLimitError
from integrations.web.fallback_webpage_reader import FallbackWebpageReader
from models.web.web_research_summary import WebFollowLink, WebPageExtraction
from workflows.web.web_research_workflow.web_research_workflow import WebResearchWorkflow


@pytest.mark.asyncio
@pytest.mark.parametrize("denied", [False, True])
async def test_navigation_keeps_links_without_becoming_article(denied):
    """denied 控制 HTTP 是否被拒；任一路径取得的导航都只返回链接。"""
    url = "https://example.org/list"
    snapshot = ('<title>栏目</title><nav><a href="/article">文章入口</a></nav>', url)
    primary, browser = AsyncMock(), AsyncMock()
    primary.download.return_value = browser.download.return_value = snapshot
    if denied:
        primary.download.side_effect = WebpageReadError("HTTP 403")
    page = await FallbackWebpageReader(primary=primary, browser=browser).read(url=url)
    assert (page.title, page.text) == ("栏目", "")
    assert list(page.links) == [{"text": "文章入口", "url": "https://example.org/article"}]
    assert browser.download.await_count == int(denied)


@pytest.mark.asyncio
async def test_timeout_triggers_edge():
    """HTTP 超时后尝试 Edge，最终 HTML 仍经过同一个正文提取入口。"""
    primary, browser = AsyncMock(), AsyncMock()
    primary.download.side_effect = WebpageReadError("网页读取超时")
    browser.download.return_value = ("<title>示例</title>", "https://example.org")
    page = await FallbackWebpageReader(primary=primary, browser=browser).read(url="https://example.org")
    browser.download.assert_awaited_once()
    assert page.title == "示例"


@pytest.mark.asyncio
async def test_size_limit_skips_edge_and_next_candidate_is_selected(caplog):
    """网页超限后不启动 Edge；工作流记录失败并继续读取已有的下一条候选。"""
    from langchain_core.tools import ToolException
    from workflows.web.web_research_workflow.research_routes import _after_fetch

    primary, browser = AsyncMock(), AsyncMock()
    primary.download.side_effect = WebpageSizeLimitError("网页超过下载字节上限，已跳过。")
    with pytest.raises(WebpageSizeLimitError):
        await FallbackWebpageReader(primary=primary, browser=browser).read(url="https://example.org/large")
    browser.download.assert_not_awaited()
    assert "event=webpage_size_limit" in caplog.text

    workflow = WebResearchWorkflow.__new__(WebResearchWorkflow)
    workflow._fetch_tool = AsyncMock()
    workflow._fetch_tool.ainvoke.side_effect = ToolException("网页超过下载字节上限，已跳过。")
    state = {"accepted": [{"candidate_id": "large", "url": "https://example.org/large"},
                           {"candidate_id": "next", "url": "https://example.org/next"}],
             "read_index": 0, "read_failures": [], "workflow_error_kind": None,
             "provided_urls_only": False, "defer_user_question": True, "page_extractions": [],
             "target_count": 2, "max_pages": 5}
    state.update(await workflow._fetch(state))
    assert state["read_failures"][0]["candidate_id"] == "large"
    assert state["accepted"][state["read_index"]]["candidate_id"] == "next"
    assert _after_fetch(state) == "fetch"


def test_chat_overview_stops_after_two_usable_sources():
    """聊天首轮达到两个有要点来源后结束，避免为了凑默认目标继续搜索。"""
    from workflows.web.web_research_workflow.research_routes import _after_fetch

    state = {
        "workflow_error_kind": None,
        "provided_urls_only": False,
        "defer_user_question": True,
        "page_extractions": [
            {"candidate_id": "source-1", "points": [{"point_id": "p1"}]},
            {"candidate_id": "source-2", "points": [{"point_id": "p2"}]},
        ],
        "target_count": 5,
        "read_index": 2,
        "accepted": [
            {"candidate_id": "source-1"},
            {"candidate_id": "source-2"},
            {"candidate_id": "source-3"},
        ],
        "max_pages": 15,
        "attempt": 1,
        "max_attempts": 6,
    }

    assert _after_fetch(state) == "finalize"


@pytest.mark.asyncio
async def test_supplied_column_selects_article_without_counting_column():
    """指定栏目只有链接时，只把模型选中的同站文章排入读取队列。"""
    url = "https://example.org/list"
    article = "https://example.org/article"
    workflow = WebResearchWorkflow.__new__(WebResearchWorkflow)
    workflow._fetch_tool, workflow._web_agent = AsyncMock(), AsyncMock()
    workflow._fetch_tool.ainvoke.return_value = {"text": "", "final_url": url, "links": [{"text": "文章", "url": article}]}
    workflow._web_agent.extract_page.return_value = WebPageExtraction(
        points=[], follow_links=[WebFollowLink(candidate_id="column", url=article)])
    update = await workflow._fetch({"question": "整理栏目文章", "read_index": 0, "accepted": [
        {"url": url, "candidate_id": "column", "search_strategies": ["user_provided"]}]})
    assert update["accepted"][1]["url"] == article
    assert update["read_index"] == 1 and "page_extractions" not in update
