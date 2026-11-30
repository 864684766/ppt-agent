"""使用项目内 ppt-master 的原生模板往返工具组装已确认的大纲。"""
import asyncio
import json
import logging
import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from integrations.presentations.ppt_master_svg_edits import update_svg
from integrations.presentations.ppt_master_visual import write_visual
from domain.uploads.office_package_validation import validate_office_package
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


def _fill_page(path, destination, title, lines):
    """优先沿用模板本页可编辑文字的位置和颜色，缺少足够空间时补充横排文字。"""
    tree = etree.parse(path, etree.XMLParser(resolve_entities=False, no_network=True))
    root = tree.getroot()
    _, _, width, height = map(float, root.get("viewBox").split())
    slots = []
    for node in list(root.iter(SVG + "text")):
        parent = next((p for p in node.iterancestors() if p.get("data-pptx-source-ref")), None)
        if parent is None or not parent.get("data-pptx-source-ref").startswith("slide:"):
            continue
        x, y, w, h = map(float, parent.get("data-pptx-frame", "0 0 0 0").split())
        if w >= width * .18 and h > 0:
            slots.append((parent, x, y, w, h, node.get("fill", "#203047")))
        # 移除模板示例文案，同时保留原生图形及背景。
        node.getparent().remove(node)
    slots.sort(key=lambda slot: (round(slot[2] / 12), slot[1]))
    used = set()
    occupied = []
    for index, text in enumerate([title, *lines]):
        # 字体替代、粗体及全角标点会增加实际宽度；左右各留 4px。
        glyph_units = max(1, len(text)) * (1.22 if index == 0 else 1.16)
        available = [slot for slot in slots if slot[0] not in used and
                     slot[3] - 8 >= glyph_units * (22 if index == 0 else 17)]
        # 模板中不同对象可能共享同一几何框，尤其是进入动画前后重叠的占位符。
        available = [slot for slot in available if not any(
            slot[1] < x+w and x < slot[1]+slot[3] and slot[2] < y+h and y < slot[2]+slot[4]
            for x, y, w, h in occupied)]
        if available:
            group, x, y, w, h, color = available[0]
            used.add(group)
            size = min(38 if index == 0 else 26, h * .75, (w - 8) / glyph_units)
        else:
            group, color = root, "#203047"
            x, w = width * .08, width * .84
            y, h = (height * .12, height * .16) if index == 0 else (height * (.29 + .145 * (index-1)), height * .125)
            group = etree.SubElement(root, SVG + "g", {"data-pptx-bounds": f"{x} {y} {w} {h}"})
            size = min(38 if index == 0 else 24, (w - 8) / glyph_units)
        occupied.append((x, y, w, h))
        label = etree.SubElement(group, SVG + "text", x=str(round(x + 4, 2)),
                                 y=str(round(y + h / 2 + size * .32, 2)), fill=color)
        label.set("font-size", str(round(size, 2)))
        if index == 0:
            label.set("font-weight", "bold")
        label.text = text
    tree.write(destination, encoding="utf-8")


def _log_quality_errors(workspace):
    """只提取生成页编号及溢出比例，诊断报告原文可能包含用户文案。"""
    path = workspace / "validation" / "svg_quality_report.json"
    try:
        report = json.loads(path.read_text(encoding="utf8"))
        for item in report["files"]:
            page = re.fullmatch(r"output_(\d+)\.svg", item["file"])
            for error in item["errors"]:
                ratio = re.search(r"overflow horizontal ([0-9.]+)%", error)
                logger.error("event=ppt_master_quality_error page=%s horizontal_overflow_pct=%s",
                             int(page[1]) if page else "unknown", ratio[1] if ratio else "unknown")
    except (OSError, ValueError, KeyError, TypeError):
        logger.warning("event=ppt_master_quality_report_unavailable")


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
        for page, lines in zip(pages, highlights, strict=True):
            kind = visual_kind(page.title) if page.role == "content" else None
            content = [b.content for b in page.bullets]
            visual = page.visual
            if visual is None and kind:
                visual = read_visual(kind, content, page.title)
            if visual is None and page.role == "content" and len(content) > 1:
                visual = read_visual("list", lines, page.title)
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

    async def polish_typography(self, source, folder):
        """导入一次，处理每页可编辑文字后统一校验并导出。"""
        return await self._execute(source, folder, self._polish_pages)

    @staticmethod
    def _polish_pages(workspace):
        pages = sorted((workspace / "authoring-svg-flat").glob("slide_*.svg"), key=lambda p: int(p.stem.split("_")[-1]))
        count = 0
        for index, path in enumerate(pages):
            count += polish_slide_text(path, bookend=index in (0, len(pages)-1))
        logger.info("event=template_typography pages=%d text_objects=%d", len(pages), count)
        if not count:
            raise ValueError("当前演示文稿缺少可调整的原生文本框。")

    async def append(self, source, folder, count, title, body, visual=None, *, sources=()):
        return await self._execute(source, folder, self._append_page, count, title, body, visual, sources, native_chart=bool(visual))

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
                    _log_quality_errors(workspace)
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

    def _append_page(self, workspace, count, title, body, visual, sources):
        authoring = workspace / "authoring-svg-flat"
        reference = max(1, count - 1)
        name = "appended.svg"
        path = authoring / f"slide_{reference:02}.svg"
        if visual:
            write_visual(path, authoring/name, title, visual, self.directory/"ppt-master/scripts")
        else:
            _fill_page(path, authoring/name, title, body.splitlines())
        if sources:
            notes = workspace / "notes"
            notes.mkdir(exist_ok=True)
            (notes / "appended.md").write_text("\n\n".join([title, *sources]), encoding="utf8")
        roster = [{"source_slide": n} for n in range(1,count+1)]
        roster.append({"source_slide": reference, "svg": name})
        (workspace / "page_plan.json").write_text(json.dumps({"schema":"ppt-master.roundtrip-page-plan.v1",
                                                               "pages":roster}), encoding="utf8")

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
                _fill_page(path, authoring/f"{name}.svg", page.title, lines)
            (notes / f"{name}.md").write_text("\n\n".join(b.content for b in page.bullets) or page.title, encoding="utf8")
            roster.append({"source_slide": ref, "svg": f"{name}.svg"})
        (workspace / "page_plan.json").write_text(json.dumps({"schema": "ppt-master.roundtrip-page-plan.v1",
                                                              "pages": roster}), encoding="utf8")
