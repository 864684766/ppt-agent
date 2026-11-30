"""读取可替换的大纲和本地 PPTX，重放模型连接失败后生成成品的完整制作步骤。"""
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from openai import APIConnectionError
from pptx import Presentation

from integrations.presentations.ppt_master_renderer import PptMasterRenderer
from agents.presentations.presentation_agent import PresentationAgent
from models.presentations.presentation_build_request import PresentationBuildRequest


@pytest.mark.asyncio
async def test_build_from_saved_outline(tmp_path):
    root = Path(__file__).resolve().parents[1]
    payload = PresentationBuildRequest.model_validate_json(
        (root / "tests/fixtures/presentation_build.json").read_text(encoding="utf-8-sig"))
    template = root / "ppt-demo" / payload.template_key
    # 模拟模型不可达，文件读取、参考页复制、成品写入和结构检查均真实执行。
    model = Mock()
    model.with_structured_output.return_value.ainvoke = AsyncMock(
        side_effect=APIConnectionError(request=httpx.Request("POST","https://example.invalid")))
    agent = PresentationAgent(tmp_path, model, print, AsyncMock(side_effect=AssertionError("意外询问")), renderer=PptMasterRenderer(root / "skills"))
    output, count = await agent.build(template, payload.outline)
    deck = Presentation(output)
    assert len(deck.slides) == count == len(payload.outline.slides)
    for slide, expected in zip(deck.slides, payload.outline.slides, strict=True):
        from integrations.presentations.presentation_text_writer import _text_shapes
        text = "\n".join(s.text for s in _text_shapes(slide.shapes))
        assert expected.title in text
        assert all(b.content in text for b in expected.bullets)
    print("生成文件：", output)
