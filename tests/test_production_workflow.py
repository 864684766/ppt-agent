"""离线验证制作任务状态、回答和原子发布，以及残缺模板的实际生成。"""
import asyncio
from pathlib import Path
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
        jobs.answer(task.task_id, "2")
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
    agent = PresentationAgent(tmp_path, Mock(), events.append, Mock())
    pages = [{"role":"content","title":f"第{i}课","bullets":[{"content":"练习并复盘","point_ids":["p1"]}]} for i in range(1,9)]
    output,count = await agent.build(path, PresentationOutline(title="学习安排",slides=pages))
    assert count == 10 and path.read_bytes() == before
    assert "根据模板版式创建参考页" in events and "补全模板参考页" in events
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


def test_object_edits_are_applied_to_new_version(tmp_path):
    from pptx.util import Inches
    from integrations.presentations.presentation_edits import edit_presentation
    from models.presentations.production_task import ObjectEdit
    source, dest = tmp_path/"before.pptx", tmp_path/"after.pptx"
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    box = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1))
    box.text = "旧标题"
    deck.save(source)
    original = source.read_bytes()
    edit_presentation(source,dest,[
        ObjectEdit(page=1, shape_id=box.shape_id, text="新标题", color="#123456", font="Arial",
                   size=23, x=2,y=1.5,width=5,height=1.2),
        ObjectEdit(page=1, color="#EEEEEE")])
    after = Presentation(dest).slides[0]
    shape = after.shapes[0]
    assert shape.text == "新标题" and shape.left == Inches(2) and shape.width == Inches(5)
    font = shape.text_frame.paragraphs[0].runs[0].font
    assert (font.name, font.size.pt, str(font.color.rgb)) == ("Arial",23,"123456")
    assert str(after.background.fill.fore_color.rgb) == "EEEEEE" and source.read_bytes() == original

@pytest.mark.asyncio
@pytest.mark.parametrize("model_pages,expected", [([2,3],[1,2,3,4]), ([1,99],[1,2,2,4])])
async def test_content_pages_match_separately(tmp_path, model_pages, expected):
    from types import SimpleNamespace
    from models.presentations.production_task import LayoutChoice
    pages = [{"slide_number": n, "shapes": []} for n in range(1,5)]
    outline = SimpleNamespace(slides=[SimpleNamespace(role=r,title=r,bullets=[]) for r in ("cover","content","content","closing")])
    agent = PresentationAgent(tmp_path, Mock(), print, AsyncMock(side_effect=AssertionError("意外询问")))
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
        RevisionIntent(action="edit"),
    ])
    model.with_structured_output.return_value.ainvoke = invoke
    analysis = RequestAnalysisAgent(model=model, prompt="")
    agent = PresentationAgent(tmp_path, model, lambda _: None, AsyncMock(return_value="是，增加一页"), request_analysis=analysis)
    added, count = await agent.revise(source, "补充每周复盘")
    assert count == 2 and "增加一页" in str(invoke.await_args)
    title = next(s for s in Presentation(added).slides[1].shapes if s.has_text_frame and s.text == "每周复盘")
    agent.decide = AsyncMock(return_value=FeedbackPlan(edits=[ObjectEdit(page=2, shape_id=title.shape_id, text="执行回顾")]))
    edited, count = await agent.revise(added, "把最后一页标题改成执行回顾")
    assert count == 2
    assert any(s.has_text_frame and s.text == "执行回顾" for s in Presentation(edited).slides[1].shapes)
