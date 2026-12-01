"""按真实页码和对象编号分批生成编辑操作，每批只负责自己的目标。"""
import asyncio
import json
import logging
from time import perf_counter
from collections import deque

from diagnostics.model_length_usage import length_usage

from openai import APITimeoutError, LengthFinishReasonError

from models.presentations.production_task import FeedbackPlan


logger = logging.getLogger(__name__)


async def plan_feedback_batches(decide, progress, pages, request, selected=None, *, timeout_seconds=60, ask_retry=None):
    """返回完整操作列表及待澄清问题。超长批次二分，最小批仍超长则交由用户补充。"""
    pending = deque()
    for number in dict.fromkeys(selected or range(1, len(pages) + 1)):
        targets = [(number, {"id": None, "type": "页面背景"})]
        targets.extend((number, item) for item in pages[number - 1])
        pending.extend(targets[i:i + 24] for i in range(0, len(targets), 24))
    edits = []
    prompt = ("结合总页数、用户要求和澄清记录，只输出本批涉及的修改。page 是原始页码，shape_id 是对象 id，"
              "修改背景色只填 color。用户需要新增曲线装饰时，在包含页面背景的批次返回 {page,decoration:'ripple'} 表示扩散弧线，或 wave 表示平行波浪线；允许 color 指定线条色。无需选择或修改已有文字对象。位置尺寸单位英寸，字号单位磅。不涉及本批时返回空 edits。"
              "确实需要用户澄清时填 question。一个对象的属性尽量合并。")
    attempt = 0
    while pending:
        batch = pending.popleft()
        progress(f"编排第 {batch[0][0]} 至 {batch[-1][0]} 页的修改")
        attempt += 1
        payload = {**request, "总页数": len(pages), "本批目标": batch}
        started = perf_counter()
        logger.info("event=revision_batch_start batch=%d pages=%d-%d targets=%d payload_chars=%d",
                    attempt, batch[0][0], batch[-1][0], len(batch), len(json.dumps(payload, ensure_ascii=False)))
        try:
            while True:
                try:
                    async with asyncio.timeout(timeout_seconds):
                        plan = await decide(FeedbackPlan, prompt, payload)
                    break
                except (TimeoutError, APITimeoutError) as error:
                    page = batch[0][0]
                    logger.warning("event=revision_batch_timeout batch=%d page=%d targets=%d limit_s=%s elapsed_ms=%.0f",
                                   attempt, page, len(batch), timeout_seconds, (perf_counter() - started) * 1000)
                    if ask_retry is None:
                        raise
                    answer = await ask_retry(
                        f"第 {page} 页的模型请求超时，已保留前面批次。回复“重试”继续本批，或取消制作。")
                    if not answer.strip():
                        raise TimeoutError from error
                    if answer.strip() not in {"重试", "继续", "再试一次"}:
                        payload = {**payload, "本批补充要求": answer}
                    progress(f"重试第 {page} 页的修改")
                    started = perf_counter()
            logger.info("event=revision_batch_reply batch=%d edits=%d needs_answer=%s elapsed_ms=%.0f",
                        attempt, len(plan.edits), bool(plan.question), (perf_counter() - started) * 1000)
        except LengthFinishReasonError as error:
            logger.warning("event=revision_batch_length batch=%d next=%s elapsed_ms=%.0f prompt_tokens=%s completion_tokens=%s reasoning_tokens=%s",
                           attempt, "split" if len(batch) > 1 else "ask", (perf_counter() - started) * 1000, *length_usage(error))
            middle = len(batch) // 2
            if not middle:
                return [], f"第 {batch[0][0]} 页单个对象的修改仍超过模型输出上限，请缩短替换文本或简化本轮要求。"
            pending.appendleft(batch[middle:])
            pending.appendleft(batch[:middle])
            continue
        if plan.question:
            return [], plan.question
        allowed = {(page, obj["id"]) for page, obj in batch}
        if any((op.page, op.shape_id) not in allowed for op in plan.edits):
            return [], "请确认要修改的页码和对象，当前操作与页面对象不对应。"
        edits.extend(plan.edits)
    return edits, ""
