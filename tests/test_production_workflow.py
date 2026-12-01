"""离线验证制作任务状态、回答和原子发布，以及残缺模板的实际生成。"""
import asyncio
from pathlib import Path
from integrations.presentations.ppt_master_renderer import PptMasterRenderer
from unittest.mock import AsyncMock, Mock
from uuid import uuid4
from pptx import Presentation
import pytest
from api.presentations.production_jobs import ProductionJobs
from agents.presentations.presentation_agent import PresentationAgent
from models.outlines.presentation_outline import PresentationOutline


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [True, False])
async def test_waiting_task_only_publishes_after_answer(tmp_path, cancel):
    jobs = ProductionJobs(tmp_path)
    waiting = asyncio.Event()
    async def work(folder, progress, ask):
        waiting.set()
        answer = await ask("请指定参考页")
        path = folder / "result.pptx"
        path.write_bytes(answer.encode())
        return path, 1
    parent = uuid4()
    task = jobs.submit(work, parent)
    worker = jobs.workers[task.task_id]
    await waiting.wait()
    assert task.status == "awaiting_user" and task.parent_id == parent
    if cancel:
        jobs.cancel(task.task_id)
    else:
        assert jobs.answer(task.task_id, "2").status == "running"
    await asyncio.gather(worker, return_exceptions=True)
    if cancel:
        assert task.status == "cancelled" and not list(tmp_path.iterdir())
    else:
        assert task.status == "completed" and (tmp_path/f"{task.artifact_id}.pptx").read_bytes() == b"2"


@pytest.mark.asyncio
async def test_empty_template_creates_reference_and_completes_eight_pages(tmp_path: Path):
    path = tmp_path/"template.pptx"
    Presentation().save(path)
    before = path.read_bytes()
    events = []
    agent = PresentationAgent(tmp_path, Mock(), events.append, Mock(), renderer=PptMasterRenderer(Path(__file__).resolve().parents[1] / "skills"))
    pages = [{"role":"content","title":f"第{i}课","bullets":[{"content":"练习并复盘","point_ids":["p1"]}]} for i in range(1,9)]
    output,count = await agent.build(path, PresentationOutline(title="学习安排",slides=pages))
    assert count == 10 and path.read_bytes() == before
    assert "根据模板版式创建参考页" in events and "使用 ppt-master 编排模板页面" in events
    deck = Presentation(output)
    for n,slide in enumerate(list(deck.slides)[1:-1],1):
        assert f"第{n}课" in [s.text for s in slide.shapes if s.has_text_frame]

@pytest.mark.asyncio
async def test_failed_job_keeps_private_files_out_of_downloads(tmp_path):
    jobs = ProductionJobs(tmp_path)
    async def fail(folder, progress, ask):
        progress("检查成品")
        (folder/"partial.pptx").write_bytes(b"partial")
        raise RuntimeError("internal diagnostic")
    task = jobs.submit(fail)
    await jobs.workers[task.task_id]
    assert task.status == "failed" and task.artifact_id is None
    assert "检查成品" in task.message and "internal diagnostic" not in task.message
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_object_edits_are_applied_to_new_version(tmp_path):
    from pptx.util import Inches
    renderer = PptMasterRenderer(Path(__file__).resolve().parents[1] / "skills")
    from models.presentations.production_task import ObjectEdit
    source, dest = tmp_path/"before.pptx", tmp_path/"after.pptx"
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    box = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1))
    box.text = "旧标题"
    deck.save(source)
    original = source.read_bytes()
    dest = await renderer.edit(source,tmp_path,[
        ObjectEdit(page=1, shape_id=box.shape_id, text="新标题", color="#123456", font="Arial",
                   size=23, x=2,y=1.5,width=5,height=1.2),
        ObjectEdit(page=1, color="#EEEEEE")])
    after = Presentation(dest).slides[0]
    shape = next(s for s in after.shapes if s.has_text_frame and s.text == "新标题")
    assert shape.text == "新标题" and shape.left == Inches(2) and shape.width == Inches(5)
    font = shape.text_frame.paragraphs[0].runs[0].font
    assert (font.name, font.size.pt, str(font.color.rgb)) == ("Arial",23,"123456")
    assert source.read_bytes() == original

@pytest.mark.asyncio
@pytest.mark.parametrize("model_pages,expected", [([2,3],[1,2,3,4]), ([1,99],[1,2,2,4])])
async def test_content_pages_match_separately(tmp_path, model_pages, expected):
    from types import SimpleNamespace
    from models.presentations.production_task import LayoutChoice
    pages = [{"slide_number": n, "shapes": []} for n in range(1,5)]
    outline = SimpleNamespace(slides=[SimpleNamespace(role=r,title=r,bullets=[]) for r in ("cover","content","content","closing")])
    agent = PresentationAgent(tmp_path, Mock(), print, AsyncMock(side_effect=AssertionError("意外询问")), renderer=Mock())
    agent.decide = AsyncMock(return_value=LayoutChoice(references=model_pages))
    assert await agent._page_references(None,outline,{"slides":pages,"slide_height_emu":100}) == expected

@pytest.mark.asyncio
async def test_preview_append_then_edit_current_file(tmp_path):
    from agents.materials.request_analysis_agent import RequestAnalysisAgent
    from models.presentations.production_task import FeedbackPlan, ObjectEdit, RevisionIntent

    deck = Presentation()
    deck.slides.add_slide(deck.slide_layouts[6])
    source = tmp_path / "original.pptx"
    deck.save(source)
    model = Mock()
    invoke = AsyncMock(side_effect=[
        RevisionIntent(action="clarify", question="想新增独立页面吗？"),
        RevisionIntent(action="append", title="每周复盘", body="记录完成情况"),
        RevisionIntent(action="edit",pages=[2]),
    ])
    model.with_structured_output.return_value.ainvoke = invoke
    analysis = RequestAnalysisAgent(model=model, prompt="")
    agent = PresentationAgent(tmp_path, model, lambda _: None, AsyncMock(return_value="是，增加一页"), request_analysis=analysis, renderer=PptMasterRenderer(Path(__file__).resolve().parents[1] / "skills"))
    added, count = await agent.revise(source, "补充每周复盘")
    assert count == 2 and "增加一页" in str(invoke.await_args)
    assert [(s.title, [b.content for b in s.bullets]) for s in agent.appended_slides] == [("每周复盘", ["记录完成情况"])]
    title = next(s for s in Presentation(added).slides[1].shapes if s.has_text_frame and s.text == "每周复盘")
    agent.decide = AsyncMock(return_value=FeedbackPlan(edits=[ObjectEdit(page=2, shape_id=title.shape_id, text="执行回顾")]))
    edited, count = await agent.revise(added, "把最后一页标题改成执行回顾")
    assert count == 2
    assert any(s.has_text_frame and s.text == "执行回顾" for s in Presentation(edited).slides[1].shapes)

@pytest.mark.asyncio
async def test_truncated_edit_batch_splits_only_failed_batch():
    from openai import LengthFinishReasonError
    from openai.types.chat import ChatCompletion
    from agents.presentations.feedback_batches import plan_feedback_batches
    from models.presentations.production_task import FeedbackPlan, ObjectEdit
    sizes = []
    async def decide(schema, prompt, data):
        batch = data["本批目标"]
        sizes.append(len(batch))
        if len(batch) == 24:
            raise LengthFinishReasonError(completion=ChatCompletion.model_construct())
        return FeedbackPlan(edits=[ObjectEdit(page=n, shape_id=obj["id"], color="#FFFFFF") for n, obj in batch])
    edits, question = await plan_feedback_batches(decide, lambda _: None, [[{"id": i+1} for i in range(24)]], {})
    assert sizes == [24, 12, 12, 1] and not question
    assert [op.shape_id for op in edits] == [None, *range(1,25)]


@pytest.mark.asyncio
async def test_revision_intent_retries_truncated_clarification():
    from agents.materials.request_analysis_agent import RequestAnalysisAgent
    from models.presentations.production_task import RevisionIntent
    from openai import LengthFinishReasonError
    from openai.types.chat import ChatCompletion
    model = Mock()
    invoke = AsyncMock(side_effect=[LengthFinishReasonError(completion=ChatCompletion.model_construct()), RevisionIntent(action="edit")])
    model.with_structured_output.return_value.ainvoke = invoke
    agent = RequestAnalysisAgent(model=model, prompt="")
    intent = await agent.analyze_revision("修改标题", [["原页面"]], [{"问题":"改哪一页", "回答":"第二页"}])
    assert intent.action == "edit" and invoke.await_count == 2
    assert "第二页" in str(invoke.await_args) and "原页面" not in str(invoke.await_args)

@pytest.mark.parametrize("instruction,expected", [
    ("整体文字再调整一下，保持和模板风格一致，并且格式上要优化一下，保证是美观大方", True),
    ("整份文字按照模板统一格式，另把第2页改成蓝色", False),
    ("保持模板风格，调整第3页排版", False),
])
def test_whole_deck_typography_scope(instruction, expected):
    from agents.presentations.revision_pages import whole_deck_typography
    assert whole_deck_typography(instruction) == expected

@pytest.mark.parametrize("data,expected", [
    ("Q1=100\nQ2=0\nQ3=300\nQ4=400", 4),
    ("Q1=100；Q1=100", 0),
    ("Q1=0；Q2=0", 0),
    ("Q1=-1；Q2=2", 0),
])
def test_pie_requires_usable_supplied_values(data, expected):
    from domain.presentations.visual_data import read_visual
    result = read_visual("pie",data.splitlines(),"测试")
    assert (len(result.data["categories"]) if result else 0) == expected

@pytest.mark.asyncio
async def test_edit_timeout_retries_only_unfinished_page():
    from agents.presentations.feedback_batches import plan_feedback_batches
    from models.presentations.production_task import FeedbackPlan, ObjectEdit

    calls = []
    async def decide(schema, prompt, data):
        page, obj = data["本批目标"][0]
        calls.append(page)
        if calls == [1, 2]:
            raise TimeoutError
        return FeedbackPlan(edits=[ObjectEdit(page=page, shape_id=obj["id"], color="#FFFFFF")])

    answer = AsyncMock(return_value="重试")
    edits, question = await plan_feedback_batches(decide, lambda _: None, [[], []], {}, ask_retry=answer)
    assert calls == [1, 2, 2]
    assert [edit.page for edit in edits] == [1, 2] and not question
    answer.assert_awaited_once()

@pytest.mark.asyncio
async def test_production_event_stream_answer_and_reconnect(tmp_path):
    """订阅在确认时结束，重新连接可读到任务的最终快照。"""
    import json
    import httpx
    from fastapi import FastAPI
    from api.routes.presentation_routes import router

    app = FastAPI()
    app.include_router(router)
    jobs = app.state.production_jobs = ProductionJobs(tmp_path)
    async def work(folder, progress, ask):
        await ask("请确认标题")
        path = folder / "file.pptx"
        path.write_bytes(b"sample")
        return path, 1

    task = jobs.submit(work)
    path = f"/presentations/tasks/{task.task_id}"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        async def last_event():
            response = await client.get(path + "/events")
            assert response.headers["content-type"].startswith("text/event-stream")
            return json.loads([line[6:] for line in response.text.splitlines() if line.startswith("data: ")][-1])

        assert (await last_event())["status"] == "awaiting_user"
        assert (await client.post(path + "/answer", json={"instruction": "确认"})).status_code == 200
        completed = await last_event()
        assert completed["status"] == "completed" and completed["artifact_id"]
        assert await last_event() == completed
        assert (await client.get(f"/presentations/tasks/{uuid4()}/events")).status_code == 404

@pytest.mark.parametrize("instruction, expected", [
    ("第4页的文字和当前样式不太相符，你要重新分析保证文字和样式相符", True),
    ("第4页文字和模板风格一致，并且把标题改成交通指南", False),
])
def test_scoped_typography_intent(instruction, expected):
    from agents.presentations.revision_pages import page_typography_request
    assert page_typography_request(instruction) is expected

@pytest.mark.asyncio
async def test_two_requested_pages_retry_incomplete_plan():
    from agents.materials.request_analysis_agent import RequestAnalysisAgent
    from models.presentations.production_task import RevisionIntent

    model = Mock()
    invoke = AsyncMock(side_effect=[
        RevisionIntent(action="append", title="国家介绍"),
        RevisionIntent(action="append", append_pages=[
            {"title": "国家介绍", "lines": ["地理概况", "交通"]},
            {"title": "城市消费指数", "visual_kind": "bar"},
        ]),
    ])
    model.with_structured_output.return_value.ainvoke = invoke
    agent = RequestAnalysisAgent(model=model, prompt="")
    intent = await agent.analyze_revision("增加两页，一页介绍，另一页统计", [], [])
    assert [p.title for p in intent.append_pages] == ["国家介绍", "城市消费指数"]
    assert invoke.await_count == 2
