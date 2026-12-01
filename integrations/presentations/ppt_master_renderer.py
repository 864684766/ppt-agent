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
    """只提取生成页编号及溢出比例，诊断报告原文可能包含用户文案。"""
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
        self.directory = directory
        self.catalog = create_list_skills_tool(catalog=LocalSkillCatalog(directory=directory))
        self.reader = create_read_skill_tool(reader=LocalSkillReader(directory=directory))

    @staticmethod
    def seed_empty_template(source, folder):
        """技能导入至少需要一页。保留原母版，在任务私有副本内建立空白参考页。"""
        from pptx import Presentation
        deck = Presentation(source)
        layout = min(deck.slide_layouts, key=lambda item:len(item.placeholders))
        deck.slides.add_slide(layout)
        seed = folder / "template_seed.pptx"
        deck.save(seed)
        return seed

    @log_operation("presentation.ppt_master_delivery")
    def verify_delivery(self, path: Path, expected_count: int) -> None:
        """先应用宿主的文件资源限额，再用技能报告核对完整性和本次任务页数。"""
        limit = 50 * 1024 * 1024
        with path.open("rb") as stream:
            content = stream.read(limit + 1)
        if len(content) > limit:
            raise ValueError("成品超过 50 MiB 交付上限。")
        validate_office_package(content=content, file_format="pptx", max_uncompressed_bytes=100 * 1024 * 1024)
        script = self.directory / "ppt-master/scripts/pptx_delivery_check.py"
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
        skills = await self.catalog.ainvoke({"keyword": "ppt-master"})
        skill = next((item for item in skills["items"] if item["skill_id"] == "ppt-master"), None)
        if skill is None:
            raise ValueError("找不到 ppt-master 技能。")
        entry = await self.reader.ainvoke({"skill_id": skill["skill_id"]})
        return self.directory / entry["skill_id"] / "scripts"

    @log_operation("presentation.ppt_master")
    async def __call__(self, source, folder, pages, references, highlights):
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
        return await self._execute(source, folder, self._build_pages, pages, references, highlights, visuals,
                                   native_chart=any(v and v.kind not in ("list","numbered") for v in visuals))

    async def edit(self, source, folder, edits):
        return await self._execute(source, folder, self._edit_pages, edits)

    async def replace_visual(self, source, folder, page, title, visual, sources=()):
        return await self._execute(source, folder, self._replace_visual, page, title, visual, sources, native_chart=True)

    def _replace_visual(self, workspace, page, title, visual, sources=()):
        path = workspace / "authoring-svg-flat" / f"slide_{page:02}.svg"
        write_visual(path, path, title, visual, self.directory/"ppt-master/scripts")
        notes = workspace / "notes"
        notes.mkdir(exist_ok=True)
        (notes/f"slide_{page:02}.md").write_text("\n\n".join([title, *sources]), encoding="utf8")

    async def polish_typography(self, source, folder, targets=None):
        """导入一次，处理每页可编辑文字后统一校验并导出。"""
        return await self._execute(source, folder, self._polish_pages, targets)

    @staticmethod
    def _polish_pages(workspace, targets):
        pages = sorted((workspace / "authoring-svg-flat").glob("slide_*.svg"), key=lambda p: int(p.stem.split("_")[-1]))
        count = 0
        for index, path in enumerate(pages):
            if targets and index + 1 not in targets:
                continue
            count += polish_slide_text(path, bookend=index in (0, len(pages)-1), align_subtitle=bool(targets))
        logger.info("event=template_typography pages=%d text_objects=%d", len(pages), count)
        if not count:
            raise ValueError("当前演示文稿缺少可调整的原生文本框。")

    async def append(self, source, folder, count, title, body, visual=None, *, sources=()):
        return await self.append_pages(source, folder, count, [(title, body, visual, sources)])

    async def append_pages(self, source, folder, count, pages):
        """一次导入、编排并导出所有新增页，任何一页失败都不发布部分产物。"""
        return await self._execute(source, folder, self._append_pages, count, pages,
                                   native_chart=any(visual for _, _, visual, _ in pages))

    async def _execute(self, source, folder, prepare, *args, native_chart=False):
        scripts = await self._scripts()
        with TemporaryDirectory(dir=folder) as tmp:
            return await asyncio.to_thread(self._roundtrip, scripts, source, folder, Path(tmp)/"roundtrip", prepare, args, native_chart)

    @staticmethod
    def _roundtrip(scripts, source, folder, workspace, prepare, args, native_chart):
        def run(script, *arguments):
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

        run("pptx_to_svg.py", source, "-o", workspace, "--inheritance-mode", "both", "--roundtrip")
        prepare(workspace, *args)
        authoring = workspace / "authoring-svg-flat"
        run("svg_authoring_view.py", authoring, "--refresh-summary")
        run("svg_quality_checker.py", workspace, "--roundtrip", "--json")
        path = folder / (workspace.parent.name + ".pptx")
        options = ["--native-charts-and-tables"] if native_chart else []
        run("svg_to_pptx.py", workspace, "--roundtrip", *options, "-o", path)
        return path


    @staticmethod
    def _edit_pages(workspace, edits):
        by_page = {}
        for edit in edits:
            by_page.setdefault(edit.page, []).append(edit)
        for page, changes in by_page.items():
            update_svg(workspace / "authoring-svg-flat" / f"slide_{page:02}.svg", changes)

    def _append_pages(self, workspace, count, pages):
        authoring = workspace / "authoring-svg-flat"
        notes = workspace / "notes"
        notes.mkdir(exist_ok=True)
        layouts = {}
        closing = None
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
        (workspace / "page_plan.json").write_text(json.dumps({
            "schema": "ppt-master.roundtrip-page-plan.v1", "pages": roster}), encoding="utf8")

    def _build_pages(self, workspace, pages, references, highlights, visuals):
        authoring = workspace / "authoring-svg-flat"
        notes = workspace / "notes"
        notes.mkdir(exist_ok=True)
        roster = []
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
