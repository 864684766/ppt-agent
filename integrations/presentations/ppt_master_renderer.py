"""使用项目内 ppt-master 的原生模板往返工具组装已确认的大纲。"""
import asyncio
import json
import logging
import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from integrations.presentations.template_text_layout import fill_page
from integrations.presentations.ppt_master_svg_edits import update_svg
from integrations.presentations.ppt_master_visual import write_visual
from domain.uploads.office_package_validation import validate_office_package
from domain.presentations.presentation_quality_error import PresentationQualityError
from domain.presentations.visual_data import read_visual, visual_kind
from integrations.presentations.template_typography import polish_slide_text

from lxml import etree
from diagnostics.operation_logging import log_operation
from integrations.skills.local_skill_catalog import LocalSkillCatalog
from integrations.skills.local_skill_reader import LocalSkillReader
from tools.skills.list_skills_tool import create_list_skills_tool
from tools.skills.read_skill_tool import create_read_skill_tool

logger = logging.getLogger(__name__)

SVG = "{http://www.w3.org/2000/svg}"


def _log_quality_errors(workspace) -> set[int]:
    """读取 workspace 中的质量报告，记录安全摘要并返回有错误的生成页编号。

    报告缺失或格式不符合预期时记录警告，返回已提取的编号；不记录可能包含用户文案的原文。
    """
    failed_pages = set()
    path = workspace / "validation" / "svg_quality_report.json"
    try:
        report = json.loads(path.read_text(encoding="utf8"))
        for item in report["files"]:
            page = re.fullmatch(r"output_(\d+)\.svg", item["file"])
            if page and item["errors"]:
                failed_pages.add(int(page[1]))
            for error in item["errors"]:
                ratio = re.search(r"overflow horizontal ([0-9.]+)%", error)
                rule = "multiple_text_components" if "at most one paragraph-based text component" in error else "horizontal_overflow" if ratio else "other"
                if "multi-line semantic shape text must stay one paragraph block" in error:
                    rule = "invalid_paragraph_line_break"
                logger.error("event=ppt_master_quality_error page=%s rule=%s horizontal_overflow_pct=%s",
                             int(page[1]) if page else "unknown", rule, ratio[1] if ratio else "unknown")
    except (OSError, ValueError, KeyError, TypeError):
        logger.warning("event=ppt_master_quality_report_unavailable")
    return failed_pages


class PptMasterRenderer:
    """宿主绑定可信技能目录。模型只决定页映射，无法指定命令或脚本路径。"""
    def __init__(self, directory: Path):
        """绑定技能根目录 directory，并创建技能发现与读取工具；此时不执行脚本。"""
        self.directory = directory
        # catalog 发现技能介绍；reader 读取技能内容，两者都限定在宿主传入的目录。
        self.catalog = create_list_skills_tool(catalog=LocalSkillCatalog(directory=directory))
        self.reader = create_read_skill_tool(reader=LocalSkillReader(directory=directory))

    @staticmethod
    def seed_empty_template(source, folder):
        """从 source 模板创建带一张空白参考页的副本，保存到 folder 并返回路径。

        技能导入至少需要一页；原始文件不覆盖。读取或保存失败时异常向上传播。
        """
        from pptx import Presentation
        deck = Presentation(source)
        # 选择占位符最少的版式，尽量避免新增参考页带入不必要的示例内容。
        layout = min(deck.slide_layouts, key=lambda item:len(item.placeholders))
        deck.slides.add_slide(layout)
        seed = folder / "template_seed.pptx"
        deck.save(seed)
        return seed

    @log_operation("presentation.ppt_master_delivery")
    def verify_delivery(self, path: Path, expected_count: int) -> None:
        """验证 path 成品及 expected_count 预期页数；不符合要求时抛出异常。

        先限制文件及解压大小，再运行技能的交付检查脚本；此方法不返回文件内容。
        """
        limit = 50 * 1024 * 1024
        with path.open("rb") as stream:
            content = stream.read(limit + 1)
        if len(content) > limit:
            raise ValueError("成品超过 50 MiB 交付上限。")
        # 检查 PPTX 压缩包结构及解压上限，再运行技能的检查脚本。
        validate_office_package(content=content, file_format="pptx", max_uncompressed_bytes=100 * 1024 * 1024)
        script = self.directory / "ppt-master/scripts/pptx_delivery_check.py"
        # 用当前 Python 启动子进程；最多等待 180 秒，脚本的标准输出应为 JSON 报告。
        result = subprocess.run([sys.executable, "-X", "utf8", str(script), str(path)],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=180, check=False)
        report = json.loads(result.stdout)
        status = report["status"]
        count = report["slides"]["count"]
        # 报告原文可能含模板内部路径，仅记录技能的诊断代码。
        logger.info("event=ppt_master_delivery status=%s slides=%s expected=%d errors=%s advisories=%d",
                    status, count, expected_count, [issue["code"] for issue in report["errors"]],
                    len(report["advisories"]))
        if result.returncode or status not in ("passed", "passed-with-advisories"):
            raise ValueError("ppt-master 成品交付检查失败。")
        if count != expected_count:
            raise ValueError(f"成品应有 {expected_count} 页，实际为 {count} 页。")

    async def _scripts(self):
        """发现并读取 ppt-master，返回其 scripts 目录；未找到时抛出 ValueError。"""
        # 先通过工具查找实际编号，再读取该技能，最后根据编号拼出脚本目录。
        skills = await self.catalog.ainvoke({"keyword": "ppt-master"})
        skill = next((item for item in skills["items"] if item["skill_id"] == "ppt-master"), None)
        if skill is None:
            raise ValueError("找不到 ppt-master 技能。")
        entry = await self.reader.ainvoke({"skill_id": skill["skill_id"]})
        return self.directory / entry["skill_id"] / "scripts"

    @log_operation("presentation.ppt_master")
    async def __call__(self, source, folder, pages, references, highlights):
        """用 source 模板生成 PPTX，返回 folder 下的成品路径。

        pages 为目标页面，references 是对应的模板页码，highlights 是放映短句。
        页面视觉数据缺省时尝试从正文识别；导入、质量检查或导出失败会抛出异常。
        实例可像函数一样被调用，是因为 Python 使用此 __call__ 方法。
        """
        visuals = []
        for page in pages:
            kind = visual_kind(page.title) if page.role == "content" else None
            content = [b.content for b in page.bullets]
            visual = page.visual
            if visual is None and kind:
                visual = read_visual(kind, content, page.title)
            if visual is None and page.role == "content" and not kind:
                # 可解析的列与行适合表格；同口径分类数值适合对比图。普通文字沿用参考页。
                visual = read_visual("table", content, page.title) or read_visual("column", content, page.title)
            visuals.append(visual)
        # _execute 统一执行导入和导出；_build_pages 是中间编排页面的回调。
        return await self._execute(source, folder, self._build_pages, pages, references, highlights, visuals,
                                   native_chart=any(v and v.kind not in ("list","numbered") for v in visuals))

    async def edit(self, source, folder, edits):
        """将 edits 编辑计划应用到 source，返回 folder 下新文件的路径。"""
        return await self._execute(source, folder, self._edit_pages, edits)

    async def replace_visual(self, source, folder, page, title, visual, sources=()):
        """用 visual 替换 source 的指定 page，title 和 sources 写入页面备注。"""
        return await self._execute(source, folder, self._replace_visual, page, title, visual, sources, native_chart=True)

    def _replace_visual(self, workspace, page, title, visual, sources=()):
        """在导入后的 workspace 中替换目标 SVG，并将标题和来源写入备注。"""
        path = workspace / "authoring-svg-flat" / f"slide_{page:02}.svg"
        # 输入和输出是同一 SVG 路径；这里只修改临时工作区，不覆盖原始 PPTX。
        write_visual(path, path, title, visual, self.directory/"ppt-master/scripts")
        notes = workspace / "notes"
        notes.mkdir(exist_ok=True)
        (notes/f"slide_{page:02}.md").write_text("\n\n".join([title, *sources]), encoding="utf8")

    async def polish_typography(self, source, folder, targets=None):
        """导入一次，处理每页可编辑文字后统一校验并导出。"""
        return await self._execute(source, folder, self._polish_pages, targets)

    @staticmethod
    def _polish_pages(workspace, targets):
        """调整工作区中 targets 指定页的文字；targets 为空时处理全部页面。"""
        # 按文件名中的数字排序，避免 slide_10 排在 slide_2 前。
        pages = sorted((workspace / "authoring-svg-flat").glob("slide_*.svg"), key=lambda p: int(p.stem.split("_")[-1]))
        count = 0
        for index, path in enumerate(pages):
            if targets and index + 1 not in targets:
                continue
            # bookend 标识首尾页；polish_slide_text 返回实际处理的文字对象数。
            count += polish_slide_text(path, bookend=index in (0, len(pages)-1), align_subtitle=bool(targets))
        logger.info("event=template_typography pages=%d text_objects=%d", len(pages), count)
        if not count:
            raise ValueError("当前演示文稿缺少可调整的原生文本框。")

    async def append(self, source, folder, count, title, body, visual=None, *, sources=()):
        """追加一页：count 是原页数，visual 和 sources 分别为可选视觉数据及来源。"""
        return await self.append_pages(source, folder, count, [(title, body, visual, sources)])

    async def append_pages(self, source, folder, count, pages):
        """追加 pages 中的页面并返回新文件路径；count 是 source 的原页数。

        每页按 (标题, 正文, 视觉数据, 来源) 传入，一次导入后统一导出。
        """
        return await self._execute(source, folder, self._append_pages, count, pages,
                                   native_chart=any(visual for _, _, visual, _ in pages))

    async def _execute(self, source, folder, prepare, *args, native_chart=False):
        """准备脚本和临时工作区，在工作线程中执行一次导入、修改和导出。

        prepare 是修改工作区的回调，args 是传给回调的参数；native_chart 控制导出选项。
        返回导出路径；临时目录在完成或异常退出时清理，成品保存在 folder 中。
        """
        scripts = await self._scripts()
        # 同步子进程和文件操作放在线程里，避免阻塞异步事件循环。
        with TemporaryDirectory(dir=folder) as tmp:
            return await asyncio.to_thread(self._roundtrip, scripts, source, folder, Path(tmp)/"roundtrip", prepare, args, native_chart)

    @staticmethod
    def _roundtrip(scripts, source, folder, workspace, prepare, args, native_chart):
        """在 workspace 中调用技能脚本完成 PPTX → SVG → PPTX，返回成品路径。

        scripts 是技能脚本目录，prepare(workspace, *args) 执行本次页面修改；
        native_chart 决定导出时是否启用原生图表和表格。子进程失败时异常向上传播。
        """
        def run(script, *arguments):
            # 所有脚本使用当前 Python，超时或非零退出码会终止本次流程。
            logger.info("event=ppt_master_step_start script=%s", script)
            result = subprocess.run([sys.executable, "-X", "utf8", str(scripts / script), *map(str, arguments)],
                           check=False, timeout=180, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if result.returncode:
                logger.error("event=ppt_master_step_failed script=%s exit_code=%d", script, result.returncode)
                if script == "svg_quality_checker.py":
                    pages = _log_quality_errors(workspace)
                    if pages:
                        numbers = "、".join(map(str, sorted(pages)))
                        raise PresentationQualityError(f"第 {numbers} 页的模板排版未通过成品导出前校验。")
                result.check_returncode()

        # 1. 导入 PPTX 到临时工作区，保留往返导出所需的页面与继承信息。
        run("pptx_to_svg.py", source, "-o", workspace, "--inheritance-mode", "both", "--roundtrip")
        # 2. 按本次操作生成或修改工作区内的页面；args 在这里展开为回调参数。
        prepare(workspace, *args)
        authoring = workspace / "authoring-svg-flat"
        # 3. 刷新编排摘要并检查页面质量；检查通过后才进入导出步骤。
        run("svg_authoring_view.py", authoring, "--refresh-summary")
        run("svg_quality_checker.py", workspace, "--roundtrip", "--json")
        path = folder / (workspace.parent.name + ".pptx")
        options = ["--native-charts-and-tables"] if native_chart else []
        # 4. 导出到任务目录而不是临时工作区，以便清理工作区后仍可访问成品。
        run("svg_to_pptx.py", workspace, "--roundtrip", *options, "-o", path)
        return path


    @staticmethod
    def _edit_pages(workspace, edits):
        """按页归集 edits，再让 update_svg 对每张页面一次应用对应修改。"""
        by_page = {}
        for edit in edits:
            by_page.setdefault(edit.page, []).append(edit)
        for page, changes in by_page.items():
            update_svg(workspace / "authoring-svg-flat" / f"slide_{page:02}.svg", changes)

    def _append_pages(self, workspace, count, pages):
        """为新增 pages 选参考版式、写入页面和备注，并生成完整的页面顺序计划。

        count 是已有页数；workspace 是已导入的临时目录，本方法不直接导出 PPTX。
        """
        authoring = workspace / "authoring-svg-flat"
        notes = workspace / "notes"
        notes.mkdir(exist_ok=True)
        layouts = {}
        closing = None
        # 收集已有页面的文本区域，识别结尾页，以便在结尾之前插入新增页。
        for number in range(1, count + 1):
            path = authoring / f"slide_{number:02}.svg"
            root = etree.parse(path, etree.XMLParser(resolve_entities=False, no_network=True)).getroot()
            frames = []
            titles = []
            for group in root:
                if not group.get("data-pptx-source-ref", "").startswith("slide:"):
                    continue
                labels = list(group.iter(SVG + "text"))
                if labels and group.get("data-pptx-frame"):
                    frame = tuple(map(float, group.get("data-pptx-frame").split()))
                    frames.append(frame)
                    titles.append("".join(labels[0].itertext()).strip())
            note = notes / f"slide_{number:02}.md"
            role_marker = note.exists() and note.read_text(encoding="utf8").rstrip().endswith("<!-- ppt-agent:closing -->")
            if role_marker or titles and re.fullmatch(r"谢谢(?:大家|聆听|观看)?|感谢(?:大家|聆听|观看)|结束(?:语)?|thank\s*you|thanks|the end|Q\s*&\s*A", titles[0].strip(" !！。"), re.I):
                closing = number
            layouts[number] = (path, sorted(frames, key=lambda f: f[1])[1:])
        candidates = [n for n in layouts if n != closing and n != 1] or [1]
        roster = [{"source_slide": n} for n in layouts if n != closing]
        # 根据视觉区域面积或文字容量选择参考页，再生成 SVG 和备注。
        for index, (title, body, visual, sources) in enumerate(pages, 1):
            lines = [part.strip() for part in re.split(r"[；;\n]+", body) if part.strip()]

            def fit(number):
                regions = layouts[number][1]
                if visual and visual.kind not in ("list", "numbered"):
                    return max((w*h for _, _, w, h in regions), default=0), 0
                capacity = sorted((int(max(0, w-8)/20) * max(1, int(h/24)) for _, _, w, h in regions), reverse=True)
                demand = sorted(map(len, lines), reverse=True)
                return sum(c >= d for c, d in zip(capacity, demand)), -abs(len(regions)-len(lines))

            reference = max(candidates, key=fit)
            path = layouts[reference][0]
            name = f"appended_{index:03}"
            if visual:
                write_visual(path, authoring/f"{name}.svg", title, visual, self.directory/"ppt-master/scripts")
            else:
                fill_page(path, authoring/f"{name}.svg", title, lines)
            (notes / f"{name}.md").write_text("\n\n".join([title, *lines, *sources]), encoding="utf8")
            roster.append({"source_slide": reference, "svg": f"{name}.svg"})
        if closing is not None:
            roster.append({"source_slide": closing})
        logger.info("event=append_page_plan existing=%d added=%d closing=%s", count, len(pages), closing)
        # page_plan 指明导出时页面顺序及每页对应的来源页面和 SVG。
        (workspace / "page_plan.json").write_text(json.dumps({
            "schema": "ppt-master.roundtrip-page-plan.v1", "pages": roster}), encoding="utf8")

    def _build_pages(self, workspace, pages, references, highlights, visuals):
        """按一一对应的页面、模板页码、短句和视觉数据编排新文稿。

        写入临时 SVG、完整正文备注和 page_plan；最终导出由 _roundtrip 负责。
        """
        authoring = workspace / "authoring-svg-flat"
        notes = workspace / "notes"
        notes.mkdir(exist_ok=True)
        roster = []
        # strict=True 要求三个序列长度一致，避免页面和参考版式静默错位。
        for i, (page, ref, lines) in enumerate(zip(pages, references, highlights, strict=True), 1):
            name = f"output_{i:03}"
            path = authoring / f"slide_{ref:02}.svg"
            visual = visuals[i-1]
            if visual:
                write_visual(path, authoring/f"{name}.svg", page.title, visual, self.directory/"ppt-master/scripts")
            else:
                fill_page(path, authoring/f"{name}.svg", page.title, lines)
            note = "\n\n".join(b.content for b in page.bullets) or page.title
            if page.role == "closing":
                note += "\n\n<!-- ppt-agent:closing -->"
            (notes / f"{name}.md").write_text(note, encoding="utf8")
            roster.append({"source_slide": ref, "svg": f"{name}.svg"})
        (workspace / "page_plan.json").write_text(json.dumps({"schema": "ppt-master.roundtrip-page-plan.v1",
                                                              "pages": roster}), encoding="utf8")
