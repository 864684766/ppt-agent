"""汇总已提炼资料；只处理要点，不读取文件或网页正文。"""

import asyncio
import re
import json
import logging
from time import perf_counter

from langchain_core.exceptions import OutputParserException
from langchain_core.language_models import BaseChatModel
from langchain_core.runnables import Runnable
from langchain_core.utils.json import parse_partial_json
from langchain_openai.chat_models.base import OpenAIConnectionError, OpenAITimeoutError
from openai import LengthFinishReasonError
from pydantic import ValidationError

from diagnostics.operation_logging import log_operation
from domain.materials.material_model_identifiers import MaterialModelIdentifiers
from domain.materials.outline_stream import outline_stream
from models.materials.material_summary import SkillOutlineCopy, SkillOutlineNotes, MaterialInputPoint, MaterialMergedPoint, MaterialOutlineDraft, MaterialSummary
from domain.presentations.visual_data import read_visual
from models.outlines.presentation_outline import OutlineBullet, OutlineSlide, PresentationOutline

logger = logging.getLogger(__name__)


class MaterialSummaryOutputError(ValueError):
    """模型返回的结构或引用无效，调用方可根据已提炼资料编排草稿。"""


class MaterialSummaryAgent:
    """汇总资料并按需形成大纲；模型资源由调用方管理。"""

    def __init__(self, *, model: BaseChatModel, prompt: str, retry_prompt: str, output_tokens: int = 4096,
                 batch_concurrency: int = 1) -> None:
        """配置汇总 Agent，所有构造参数都通过名称传入。

        Args:
            model: 调用方创建并负责关闭的聊天模型。这里为它配置两种 JSON
                输出结构，供普通汇总和最终大纲使用。
            prompt: 包含普通汇总规则和最终大纲规则的提示词。两部分以
                Markdown 标题「## 最终资料汇总与大纲」所在的一行分隔。
            retry_prompt: 仅在最终纯文字汇总因输出长度超限时追加的精简指令，
                必须含有非空白文字。
            output_tokens: 调用方提供的输出预算，默认 4096，须大于零。
                此处用它估算分批的字符上限，实际模型输出限制由模型客户端配置。
            batch_concurrency: 同时运行的中间汇总批次数，默认 1，允许 1 至 3。

        Raises:
            ValueError: 输出预算、并发数或重试提示词不符合要求。
        """
        if output_tokens < 1 or not 1 <= batch_concurrency <= 3 or not retry_prompt.strip():
            raise ValueError("输出预算须大于零，并发数须为1至3，重试提示词不能为空。")
        self._model = model.with_structured_output(MaterialSummary, method="json_mode")
        self._outline_model = model.with_structured_output(MaterialOutlineDraft, method="json_mode")
        self._chat = model
        # 模型只安排主题和编号，正文由程序从已提炼要点填入。
        self._prompt, _, self._final_prompt = prompt.partition("\n## 最终资料汇总与大纲\n")
        self._final_retry_prompt = retry_prompt
        # 以紧凑 JSON 的字符数估算输入规模，避免少量短内容被拆成很多批。
        self._batch_char_budget = min(12_000, output_tokens)
        self._batch_concurrency = batch_concurrency

    @log_operation("agent.MaterialSummaryAgent.prepare_skill_outline")
    async def prepare_skill_outline(self, question: str, instructions: str) -> SkillOutlineCopy:
        """一次生成技能首稿，由调用方为正文要点分配引用编号。

        Args:
            question: 用户本轮要求，包含主题、目标听众或明确指定的结构。
            instructions: 已选技能的说明正文，由工作流读取后传入。

        Returns:
            SkillOutlineCopy，包含整份大纲的标题和各页标题、正文要点。
        """
        prompt = ("根据用户要求和领域技能写可直接展示的中文大纲。只返回 JSON，"
                  '格式为 {"title":"主题","slides":[{"title":"本页主题","bullets":["具体要点"]}]}。'
                  "普通首稿写2至4页，每页1至3条一句话要点，全稿最多8条建议要点，优先满足用户明确的结构要求。"
                  "把示例行程或建议标明为建议。省略技能推广、安装和接口操作。"
                  "不声称已查询实时价格、库存或完成外部操作。")
        model = self._chat.with_structured_output(SkillOutlineCopy, method="json_mode")
        response = await model.ainvoke([("system", prompt), ("human", json.dumps(
            {"本轮要求": question, "技能说明": instructions}, ensure_ascii=False))])
        return SkillOutlineCopy.model_validate(response)

    @log_operation("agent.MaterialSummaryAgent.prepare_skill_notes")
    async def prepare_skill_notes(self, question: str, instructions: str) -> list[str]:
        """根据技能准备内容要点，供后续汇总或分页使用。

        Args:
            question: 用户本轮要求，用于确定需要准备哪些内容。
            instructions: 已选技能的说明正文，用于指导内容组织。

        Returns:
            按模型输出顺序排列的短句列表，每条已去除首尾空白。

        Raises:
            MaterialSummaryOutputError: 至少一条模型要点去除空白后为空。
        """
        model = self._chat.with_structured_output(SkillOutlineNotes, method="json_mode")
        prompt = ("按所选技能与用户主题准备可直接用于 PPT 的中文内容。输出 JSON 对象，notes 数组含 1 至 8 条短句。"
                  "针对听众写实质内容，规划请求可组织为示例安排。略过接口操作、安装步骤和技能自我介绍。"
                  "当前只可使用提供的信息，不声称已执行外部查询或脚本，不虚构个人测量值和数据。")
        reply = await model.ainvoke([("system", prompt), ("human", json.dumps(
            {"本轮要求": question, "技能说明": instructions}, ensure_ascii=False))])
        notes = [s.strip() for s in SkillOutlineNotes.model_validate(reply).notes]
        if not all(notes):
            raise MaterialSummaryOutputError("技能返回了空要点。")
        return notes

    @log_operation("agent.MaterialSummaryAgent.summarize")
    async def summarize(self, *, question: str, points: list[MaterialInputPoint],
                        final: bool = False, target_count: int = 5,
                        use_current: bool = False, include_outline: bool = True) -> MaterialSummary:
        """汇总已提炼的资料，并按调用要求生成分页大纲。

        Args:
            question: 用户当前希望解决的问题，必须含有非空白文字。
            points: 至少一条已提炼要点。每条包含原始要点编号、正文和来源引用，
                要点编号必须在本次调用内唯一。
            final: 默认 False，表示中间汇总。True 表示最终汇总，会传入来源
                与生成设置，并采用最终调用的超时策略。
            target_count: 希望覆盖的不同资料来源数，默认 5。最终调用时传给模型，
                供判断资料覆盖情况。
            use_current: 默认 False。True 表示调用方已要求使用现有资料，
                此时若要求生成大纲，模型只返回缺口也会被视为输出失败。
            include_outline: 默认 True。与 final 同为 True 时请求分页大纲，
                否则执行纯文字汇总。

        Returns:
            MaterialSummary，包含汇总要点、问题和可选大纲，引用已还原成原始编号。

        Raises:
            ValueError: 问题或要点为空、要点编号重复，或缺少最终汇总提示词。
            MaterialSummaryOutputError: 模型的结构、引用或最终结果不符合要求。
            TimeoutError: 客户端或上游发生超时，上层据此处理草稿回退。
        """
        if not question.strip() or not points:
            raise ValueError("用户问题和资料要点不能为空。")
        # 内部使用短编号减少模型输入和输出；返回前恢复原编号，来源追溯不变。
        identifiers = MaterialModelIdentifiers(points)
        data = identifiers.model_data()
        ids = set(identifiers.source_map())
        if final and not self._final_prompt.strip():
            raise ValueError("缺少最终汇总提示词。")
        batches = self._split_batches(data)
        if len(batches) > 1:
            data = await self._summarize_batches(question, batches, ids)
        if not data:
            return MaterialSummary(points=[], issues=[])
        referenced = dict.fromkeys(point_id for item in data for point_id in item["point_ids"])
        source_map = identifiers.source_map(referenced)
        result = await self._call(question, data, ids, final=final, source_map=source_map,
                                  target_count=target_count, use_current=use_current,
                                  include_outline=include_outline, identifiers=identifiers)
        if final and include_outline and not result.outline and (use_current or not result.issues):
            raise MaterialSummaryOutputError("模型未返回大纲或资料缺口。")
        if final:
            logger.info("event=material_final_result points=%d slides=%d issues=%d", len(result.points),
                        len(result.outline.slides) if result.outline else 0, len(result.issues))
        return identifiers.restore_summary(result)

    def _split_batches(self, data: list[dict]) -> list[list[dict]]:
        """按紧凑 JSON 的字符数分批，保留原顺序。

        Args:
            data: 发给模型的要点列表，每项含 content 正文和 point_ids 短编号列表。

        Returns:
            按输入顺序排列的批次列表。单条要点超出预算时仍单独保留。
        """
        batches: list[list[dict]] = [[]]
        size = 2  # JSON 数组括号。
        for item in data:
            # 加 1 预留要点之间的分隔逗号。新批次至少接收一条完整要点。
            cost = len(json.dumps(item, ensure_ascii=False, separators=(",", ":"))) + 1
            if batches[-1] and size + cost > self._batch_char_budget:
                batches.append([])
                size = 2
            batches[-1].append(item)
            size += cost
        return batches

    async def _summarize_batches(self, question: str, batches: list[list[dict]], ids: set[str]) -> list[dict]:
        """按配置并发汇总各批，将结果按原批次顺序拼接。

        Args:
            question: 本轮用户问题，所有批次共用相同的主题和要求。
            batches: 已按字符预算切分的要点批次，每批是一组模型输入字典。
            ids: 本轮全部合法要点短编号。每批调用会再收窄到该批实际发送的编号。

        Returns:
            拼接后的要点列表。任一任务抛出异常时，取消并等待其他任务后继续抛出。
        """
        logger.info("event=material_batches_start batch_count=%d point_count=%d concurrency=%d",
                    len(batches), sum(map(len, batches)), self._batch_concurrency)
        semaphore = asyncio.Semaphore(self._batch_concurrency)

        async def process(index: int, batch: list[dict]) -> list[dict]:
            """等待并发名额，汇总一批并记录执行时间。

            Args:
                index: 从 1 开始的批次序号，用于关联开始与完成日志。
                batch: 本任务处理的要点字典列表。

            Returns:
                本批汇总后的要点，或模型未按要求压缩时保留的输入。
            """
            async with semaphore:
                started = perf_counter()
                logger.info("event=material_batch_start batch=%d total=%d points=%d", index, len(batches), len(batch))
                result = await self._batch(question, batch, ids)
                logger.info("event=material_batch_completed batch=%d total=%d points=%d duration_ms=%.2f",
                            index, len(batches), len(result), (perf_counter() - started) * 1000)
                return result

        tasks = [asyncio.create_task(process(index, batch)) for index, batch in enumerate(batches, 1)]
        try:
            # gather 按传入任务的顺序返回结果，各批的实际完成时间可以不同。
            results = await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        return [point for batch in results for point in batch]

    async def _batch(self, question: str, data: list[dict], ids: set[str]) -> list[dict]:
        """压缩一批要点。遇到模型输出超限时，拆成前后两半分别处理。

        Args:
            question: 用户问题，用于判断本批应保留哪些事实。
            data: 本批待压缩的要点，按原有次序排列。
            ids: 本轮全部合法要点短编号，供模型引用校验。

        Returns:
            压缩后的要点，或压缩结果超出要求条数时保留的本批输入。

        Raises:
            LengthFinishReasonError: 仅剩一条要点且模型仍因输出超限而中断。
        """
        try:
            # 目标条数取本批条数的一半，向下取整并限制在 1 至 8 条。
            limit = max(1, min(8, len(data) // 2))
            result = await self._call(question, data, ids, point_limit=limit)
            if len(result.points) > limit:
                # 模型未按要求压缩时保留原始证据，避免按输出顺序截掉事实。
                logger.warning("event=material_batch_not_compacted input_points=%d output_points=%d",
                               len(data), len(result.points))
                return data
            return [point.model_dump() for point in result.points]
        except LengthFinishReasonError:
            if len(data) <= 1:
                raise
            middle = len(data) // 2
            return await self._batch(question, data[:middle], ids) + await self._batch(question, data[middle:], ids)

    async def _call(self, question: str, data: list[dict], ids: set[str], *, final: bool = False,
                    source_map: dict | None = None, target_count: int = 5, use_current: bool = False,
                    include_outline: bool = True, point_limit: int | None = None,
                    identifiers: MaterialModelIdentifiers | None = None) -> MaterialSummary:
        """组装一次汇总请求，调用模型并检查引用范围。

        Args:
            question: 本轮用户问题，和资料要点一起发送给模型。
            data: 本次发送的要点字典列表，每项含正文 content 和短编号列表 point_ids。
                生成大纲时，本方法会为每个条目增加供分页选择的 key。
            ids: 本轮已分配的合法要点短编号集合。校验时与本次发送的编号取交集。
            final: 默认 False，表示中间汇总。True 时附加生成设置和来源映射，
                并使用最终调用的时限与重试策略。
            source_map: 要点短编号到来源短编号列表的映射，例如 p1 对应 s1。
                仅在 final 为 True 时发送，默认为 None。
            target_count: 希望覆盖的资料来源数，默认 5，仅在最终调用时发送。
            use_current: 是否按调用方要求使用现有资料，默认 False，仅在最终调用时发送。
            include_outline: 是否请求分页大纲，默认 True。只有 final 同时为 True 才生效。
            point_limit: 可选的输出要点条数上限。提供时写入提示词，
                实际返回条数由单批调用方 _batch 检查。
            identifiers: 本次编号映射，用于将流式预览中的短编号还原为原始编号。

        Returns:
            MaterialSummary，包含要点、问题及可选大纲，此时仍使用短要点编号。

        Raises:
            MaterialSummaryOutputError: 模型结果结构无效或引用了本次未授权的编号。
            LengthFinishReasonError: 输出超限，且当前模式没有适用的重试或重试后仍超限。
        """
        # 合法引用必须同时属于本轮登记编号与本次请求实际发送的要点。
        allowed = {point_id for item in data for point_id in item["point_ids"]} & ids
        make_outline = final and include_outline
        instruction = self._final_prompt if make_outline else self._prompt
        if final:
            instruction += "\n生成设置与来源：" + json.dumps(
                {"target_count": target_count, "sources": source_map, "use_current": use_current},
                ensure_ascii=False, separators=(",", ":"))
        if point_limit is not None:
            instruction += f"\n本批最多返回{point_limit}条精简要点，保留主题所需的事实和来源编号。"
        if make_outline:
            # k1 等 key 标识当前要点条目，p1 等 point_ids 用来追溯原始资料。
            data = [{"key": f"k{index}", **item} for index, item in enumerate(data, 1)]
        message = instruction + "\n用户要求：" + question + "\n资料要点：" + json.dumps(
            data, ensure_ascii=False, separators=(",", ":"))
        model = self._outline_model if make_outline else self._model
        if final:
            logger.info("event=material_final_start input_points=%d input_chars=%d include_outline=%s target_sources=%d",
                        len(data), len(message), make_outline, target_count)
        # 模型偶尔把页面条目 key（k1）误写进问题的来源编号（p1）。
        # 不猜测替换关系，而是告知模型约定并让它重新输出；再次出错即报告失败。
        for attempt in range(2 if make_outline else 1):
            request = message
            if attempt:
                request += "\n上次编号无效。sections.keys 只用条目 key，issues.point_ids 只用输入的 point_ids；重新输出完整 JSON。"
            try:
                if make_outline and identifiers is not None and outline_stream.get() is not None:
                    response = await self._stream_outline(request, data, allowed, identifiers)
                else:
                    response = await self._invoke_with_retry(model, request, retry_connection=not final)
            except LengthFinishReasonError:
                # 中间批次交给 _batch 拆分；最终纯文字汇总可按已有规则精简重试。
                if not final or make_outline:
                    raise
                logger.warning("event=material_final_length_retry")
                response = await self._invoke_with_retry(model, request + "\n" + self._final_retry_prompt, retry_connection=False)
            try:
                result = self._to_summary(response, data)
                if (any(not set(point.point_ids).issubset(allowed) for point in result.points)
                        or any(not set(issue.point_ids).issubset(allowed) for issue in result.issues)):
                    raise MaterialSummaryOutputError("汇总或大纲引用了不存在的要点编号。")
                return result
            except (ValidationError, MaterialSummaryOutputError) as error:
                if attempt or not make_outline:
                    raise MaterialSummaryOutputError("模型返回的大纲结构或引用无效。") from error
                logger.warning("event=material_outline_reference_retry")
        raise MaterialSummaryOutputError("模型返回的大纲结构或引用无效。")

    async def _stream_outline(self, message: str, data: list[dict], allowed: set[str],
                              identifiers: MaterialModelIdentifiers) -> MaterialOutlineDraft:
        """流式解析最终大纲，已完成的页面转换为带真实引用的预览。

        message 是模型输入，data 包含本次条目编号和正文，allowed 是允许引用的
        短编号，identifiers 用于还原原始编号。流结束后返回完整校验的模型结果。
        """
        model = self._chat.bind(response_format={"type": "json_object"})
        response_text = ""
        published = 0
        async for chunk in model.astream(message):
            response_text += chunk.text
            try:
                partial = parse_partial_json(response_text)
            except (json.JSONDecodeError, TypeError):
                continue
            sections = partial.get("sections", []) if isinstance(partial, dict) else []
            # 部分 JSON 解析器可能补全末尾未结束的对象，最后一页须等下一页出现。
            completed_count = max(0, len(sections) - 1) if isinstance(sections, list) else 0
            if completed_count <= published:
                continue
            try:
                draft = MaterialOutlineDraft.model_validate({
                    "title": partial.get("title"), "sections": sections[:completed_count], "issues": [],
                })
                summary = self._to_summary(draft, data)
                if any(not set(point.point_ids).issubset(allowed) for point in summary.points):
                    raise MaterialSummaryOutputError("大纲引用了不存在的要点编号。")
                restored = identifiers.restore_summary(summary)
            except (ValidationError, MaterialSummaryOutputError, ValueError):
                continue
            if restored.outline:
                callback = outline_stream.get()
                if callback:
                    callback(restored.outline)
                published = completed_count
        try:
            return MaterialOutlineDraft.model_validate(json.loads(response_text))
        except (ValidationError, json.JSONDecodeError) as error:
            raise MaterialSummaryOutputError("模型返回的大纲结构无效。") from error

    @staticmethod
    def _to_summary(response: object, data: list[dict]) -> MaterialSummary:
        """将模型输出统一转换为 MaterialSummary，按需填回大纲正文。

        Args:
            response: 结构化模型输出。MaterialOutlineDraft 可包含分页标题和条目
                编号。普通 MaterialSummary 提供汇总要点和问题。
            data: 发送给模型的原始要点字典列表。生成大纲时，每项还带有唯一的
                key，用于取回正文 content 和来源相关的短编号 point_ids。

        Returns:
            有分页计划时返回带大纲的汇总。没有分页计划时返回模型提供的要点和问题。

        Raises:
            MaterialSummaryOutputError: 输出类型无效，或分页计划引用了未知条目。
        """
        if isinstance(response, MaterialOutlineDraft) and response.sections:
            # 批次合并后，同一输入编号可能支持多个要点。建立独立编号见 _call。
            bullets = {item["key"]: OutlineBullet(content=item["content"], point_ids=item["point_ids"]) for item in data}
            slides = []
            for section in response.sections:
                if any(key not in bullets for key in section.keys):
                    raise MaterialSummaryOutputError("大纲引用了不存在的要点编号。")
                # 按模型指定的页内顺序去重，并复制要点，避免跨页共用同一个对象。
                selected = [bullets[key].model_copy(deep=True) for key in dict.fromkeys(section.keys)]
                evidence = [b.content for b in selected]
                visual = None
                if section.display in ("list", "numbered"):
                    visual = read_visual(section.display, evidence, section.title)
                elif section.display and section.rows:
                    # 检查数据行中的数字是否都出现在本页证据中。未通过时保留文字，跳过视觉数据。
                    number = r"-?\d+(?:\.\d+)?"
                    supported = set(re.findall(number, " ".join(evidence)))
                    if set(re.findall(number, " ".join(section.rows))) <= supported:
                        visual = read_visual(section.display, section.rows, section.title)
                slides.append(OutlineSlide(role="content", title=section.title, bullets=selected, visual=visual))
            outline = PresentationOutline(title=response.title, slides=slides)
            points = [MaterialMergedPoint(content=bullet.content, point_ids=bullet.point_ids.copy())
                      for slide in slides for bullet in slide.bullets]
            return MaterialSummary(points=points, issues=response.issues, outline=outline)
        if isinstance(response, (MaterialSummary, MaterialOutlineDraft)):
            return MaterialSummary(points=response.points, issues=response.issues)
        raise MaterialSummaryOutputError("模型未返回有效的资料汇总。")

    async def _invoke_with_retry(self, model: Runnable, message: str, *, retry_connection: bool) -> object:
        """执行模型请求，按配置处理暂时性失败。

        Args:
            model: 已配置结构化输出的 LangChain Runnable，通过 ainvoke 调用。
            message: 已拼好的模型输入，包含提示词、用户问题和本次资料。
            retry_connection: True 时遇到超时或连接失败最多再尝试一次。
                False 时只尝试一次。网络超时由调用方构造的模型客户端控制。

        Returns:
            Runnable 成功返回的结构化结果，具体类型取决于传入的 model。

        Raises:
            MaterialSummaryOutputError: 模型结果无法解析或未通过结构校验。
            TimeoutError、OpenAITimeoutError、OpenAIConnectionError: 调用超时或连接失败，
                且无法再次重试。
        """
        for attempt in range(1 + int(retry_connection)):
            try:
                return await model.ainvoke(message)
            except (OutputParserException, ValidationError) as error:
                raise MaterialSummaryOutputError("模型返回的汇总格式无效。") from error
            except (TimeoutError, OpenAITimeoutError, OpenAIConnectionError) as error:
                if attempt or not retry_connection:
                    raise
                # 只重试当前批次；已完成的批次仍保存在本轮任务中。
                kind = "connection" if isinstance(error, OpenAIConnectionError) else "timeout"
                logger.warning("event=material_model_retry reason=%s max_retries=1", kind)
        raise RuntimeError("模型调用未返回结果。")
