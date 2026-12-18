"""使用固定的三国资料单独复现最终大纲编排及超时草稿。"""

from workflows.materials.conversation_workflow.conversation_report import _finalize_outline

import json
from time import perf_counter
from typing import cast

import httpx
import pytest
from langchain_openai.chat_models.base import OpenAITimeoutError

from agents.materials.material_summary_agent import MaterialSummaryAgent
from config.langsmith_tracing import LangSmithTracing
from config.logging_config import configure_logging
from config.settings import PROJECT_ROOT, Settings
from domain.materials.outline_stream import outline_stream
from integrations.llm.langchain_model_factory import create_langchain_model
from integrations.llm.model_http_logging import log_model_headers, log_model_request
from models.materials.material_collection_state import MaterialCollectionState
from models.materials.material_summary import MaterialInputPoint, MaterialReference
from workflows.materials.conversation_workflow.conversation_workflow import ConversationWorkflow


QUESTION = "介绍一下三国"
SOURCE_TEXTS = {
    "web_8f0da9b10cff24c8bdf06fb6c9c87c27430e8b74e5dd25385a4e87c06152a7ca": (
        "三国时期（220年-280年）是中国历史上汉朝结束、晋朝开始前的阶段，中国分裂为曹魏、蜀汉、东吴三个政权，形成三国鼎立局面。",
        "220年曹丕篡汉称帝建立曹魏（定都洛阳），221年刘备在成都称帝建立蜀汉，229年孙权在建邺称帝建立东吴；"
        "263年魏灭蜀，265年司马炎代魏建立西晋，280年晋灭东吴统一中国，三国时期结束。",
        "关键战役包括200年官渡之战（曹操以少胜多击败袁绍、统一北方）和208年赤壁之战（曹操败于孙刘联军、奠定三国鼎立基础）；"
        "代表人物有曹魏奠基者曹操、蜀汉开国皇帝刘备及蜀汉丞相诸葛亮（七次北伐未成功，病逝五丈原）；罗贯中《三国演义》是以该时期为背景的古典文学名著。",
    ),
    "web_060d7731c5a5b94c3bd50c8b12ccfac89a534375358607f6f1be7347d7b439c0": (
        "三国（220年－280年）是上承东汉、下启西晋的历史时期，分为曹魏、蜀汉、东吴三个政权；赤壁之战中曹操被孙刘联军击败，奠定了三国鼎立的雏型。",
        "220年曹丕篡汉称帝建立曹魏，三国历史正式开始；221年刘备在成都延续汉朝建立蜀汉，222年刘备夷陵之战失败后孙权获得荆州大部；"
        "229年孙权称帝建立东吴，至此三国正式成立。",
        "此后数十年蜀汉的诸葛亮、姜维多次北伐曹魏但未能改变三足鼎立格局；曹魏实权渐被司马懿掌控，"
        "263年司马昭发动魏灭蜀之战，265年其子司马炎废魏建西晋，280年西晋灭东吴统一中国，三国时期结束。",
    ),
}


def _sample_points() -> list[MaterialInputPoint]:
    """按用户提供的顺序组织六条要点，保留两个网页来源编号。"""
    return [
        MaterialInputPoint(
            point_id=f"web:{source_id}:{index}",
            content=content,
            references=[MaterialReference(kind="web", source_id=source_id, block_ids=[])],
        )
        for source_id, contents in SOURCE_TEXTS.items()
        for index, content in enumerate(contents, 1)
    ]


def _timeout_result(error: Exception, points: list[MaterialInputPoint]) -> dict:
    """调用对话工作流现有的草稿回退和结果收尾方法。"""
    summary_inputs = [point.model_dump(mode="json") for point in points]
    fallback = ConversationWorkflow._summary_failure_result(error, points, summary_inputs)
    assert fallback["outline_error"] == "model_timeout"
    assert fallback["outline"]
    assert fallback["summary_inputs"] == summary_inputs
    draft_point_ids = [
        point_id
        for slide in fallback["outline"]["slides"]
        for bullet in slide["bullets"]
        for point_id in bullet["point_ids"]
    ]
    assert draft_point_ids == [point.point_id for point in points]

    # 收尾方法在超时分支只读取 outline_error。报告补入两条来源的实际计数。
    report = {"issues": [], "source_count": len(SOURCE_TEXTS), "target_source_count": 2}
    final_status = _finalize_outline(cast(MaterialCollectionState, fallback), report)
    return {**fallback, **final_status}


@pytest.mark.asyncio
async def test_outline_summary_timeout() -> None:
    """复用服务的模型配置和提示词，打印最终编排结果或超时草稿。"""
    settings = Settings()
    configure_logging(directory=PROJECT_ROOT / "log", level=settings.log_level, output=settings.log_output)
    model_name = settings.get_model("outline")
    points = _sample_points()
    print(f"模型={model_name}，思考内容展示={settings.llm_show_thinking}，"
          f"客户端超时配置={settings.llm_timeout_seconds} 秒，汇总 Agent 不设置额外总时限")
    print(json.dumps({
        "question": QUESTION, "points": [point.model_dump(mode="json") for point in points],
        "final": True, "target_count": 2, "use_current": False,
    }, ensure_ascii=False, indent=2))

    tracing = LangSmithTracing(settings)
    try:
        async with httpx.AsyncClient(event_hooks={
            "request": [log_model_request], "response": [log_model_headers],
        }) as model_http:
            model = create_langchain_model(
                base_url=settings.llm_base_url,
                api_key=settings.llm_api_key,
                model_name=model_name,
                timeout_seconds=settings.llm_timeout_seconds,
                max_tokens=settings.llm_max_tokens,
                http_client=model_http,
                streaming=settings.llm_show_thinking,
            )
            prompt_directory = PROJECT_ROOT / "prompts" / "materials"
            summary_agent = MaterialSummaryAgent(
                model=model,
                prompt=(prompt_directory / "material_summary.md").read_text(encoding="utf-8"),
                retry_prompt=(prompt_directory / "material_summary_retry.md").read_text(encoding="utf-8"),
                output_tokens=settings.llm_max_tokens,
                batch_concurrency=settings.material_summary_concurrency,
            )
            started_at = perf_counter()
            stream_token = outline_stream.set(
                lambda outline: print("\n流式大纲预览：", outline.model_dump_json(indent=2))
            )
            try:
                with tracing.context():
                    summary = await summary_agent.summarize(
                        question=QUESTION, points=points, final=True,
                        target_count=2, use_current=False,
                    )
            except (TimeoutError, OpenAITimeoutError) as error:
                print(f"编排耗时 {perf_counter() - started_at:.2f} 秒，触发 {type(error).__name__}")
                timeout_result = _timeout_result(error, points)
                print(json.dumps(timeout_result, ensure_ascii=False, indent=2))
                assert timeout_result["status"] == "interrupted"
                assert timeout_result["message"] == "模型整理超时，已按提炼顺序生成带来源的草稿。"
            else:
                print(f"编排耗时 {perf_counter() - started_at:.2f} 秒，模型已返回")
                print(summary.model_dump_json(indent=2))
                assert summary.outline is not None, "模型返回了资料结果，未生成分页大纲。"
            finally:
                outline_stream.reset(stream_token)
    finally:
        tracing.close()
