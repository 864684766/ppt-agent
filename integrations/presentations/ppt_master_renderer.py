"""使用项目内 ppt-master 的原生模板往返工具组装已确认的大纲。"""
import asyncio
import json
import subprocess
import sys
from pathlib import Path

from lxml import etree
from diagnostics.operation_logging import log_operation
from integrations.skills.local_skill_catalog import LocalSkillCatalog
from integrations.skills.local_skill_reader import LocalSkillReader
from tools.skills.list_skills_tool import create_list_skills_tool
from tools.skills.read_skill_tool import create_read_skill_tool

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
    for index, text in enumerate([title, *lines]):
        available = [slot for slot in slots if slot[0] not in used and
                     slot[3] >= min(len(text), 28) * (22 if index == 0 else 17)]
        if available:
            group, x, y, w, h, color = available[0]
            used.add(group)
            size = min(38 if index == 0 else 26, h * .75, w / max(1, len(text)))
        else:
            group, color = root, "#203047"
            x, w = width * .08, width * .84
            y, h = (height * .12, height * .16) if index == 0 else (height * (.29 + .145 * (index-1)), height * .125)
            size = min(38 if index == 0 else 24, w / max(1, len(text)))
        label = etree.SubElement(group, SVG + "text", x=str(round(x + 4, 2)),
                                 y=str(round(y + h / 2 + size * .32, 2)), fill=color)
        label.set("font-size", str(round(size, 2)))
        if index == 0:
            label.set("font-weight", "bold")
        label.text = text
    tree.write(destination, encoding="utf-8")


class PptMasterRenderer:
    """宿主绑定可信技能目录。模型只决定页映射，无法指定命令或脚本路径。"""
    def __init__(self, directory: Path):
        self.directory = directory
        self.catalog = create_list_skills_tool(catalog=LocalSkillCatalog(directory=directory))
        self.reader = create_read_skill_tool(reader=LocalSkillReader(directory=directory))

    @log_operation("presentation.ppt_master")
    async def __call__(self, source, folder, pages, references, highlights):
        skills = await self.catalog.ainvoke({"keyword": "ppt-master"})
        skill = next((item for item in skills["items"] if item["skill_id"] == "ppt-master"), None)
        if skill is None:
            raise ValueError("找不到 ppt-master 技能。")
        entry = await self.reader.ainvoke({"skill_id": skill["skill_id"]})
        scripts = self.directory / entry["skill_id"] / "scripts"
        return await asyncio.to_thread(self._render, scripts, source, folder, pages, references, highlights)

    @staticmethod
    def _render(scripts, source, folder, pages, references, highlights):
        """每个任务单独导入模板，按页映射写入内容与备注，再由技能导出 PPTX。"""
        workspace = folder / "roundtrip"
        def run(script, *arguments):
            subprocess.run([sys.executable, "-X", "utf8", str(scripts / script), *map(str, arguments)],
                           check=True, timeout=180, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        run("pptx_to_svg.py", source, "-o", workspace, "--inheritance-mode", "both", "--roundtrip")
        authoring = workspace / "authoring-svg-flat"
        notes = workspace / "notes"
        notes.mkdir(exist_ok=True)
        roster = []
        for i, (page, ref, lines) in enumerate(zip(pages, references, highlights, strict=True), 1):
            name = f"output_{i:03}"
            _fill_page(authoring / f"slide_{ref:02}.svg", authoring / f"{name}.svg", page.title, lines)
            (notes / f"{name}.md").write_text("\n\n".join(b.content for b in page.bullets) or page.title, encoding="utf8")
            roster.append({"source_slide": ref, "svg": f"{name}.svg"})
        (workspace / "page_plan.json").write_text(json.dumps({"schema": "ppt-master.roundtrip-page-plan.v1",
                                                              "pages": roster}), encoding="utf8")
        run("svg_authoring_view.py", authoring, "--refresh-summary")
        run("svg_quality_checker.py", workspace, "--roundtrip", "--json")
        path = folder / "presentation.pptx"
        run("svg_to_pptx.py", workspace, "--roundtrip", "-o", path)
        return path
