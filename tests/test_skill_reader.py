"""技能入口及附属文本读取能力的离线验证。"""

import asyncio
import json
from pathlib import Path

from langchain_core.utils.function_calling import convert_to_openai_tool

import pytest

from domain.skills.skill_reader_contract import SkillReadError
from integrations.skills.local_skill_reader import LocalSkillReader
from tools.skills.read_skill_tool import create_read_skill_tool


def _make_skill(root: Path) -> None:
    """创建最小技能目录，测试不依赖项目真实技能内容。"""
    skill = root / "demo-skill"
    (skill / "references").mkdir(parents=True)
    (skill / "references" / "FORMULAS.md").write_text("BMI = weight / height", encoding="utf-8")
    (skill / "SKILL.md").write_text("---\nname: demo\ndescription: demo\n---\n", encoding="utf-8")
    (skill / "private.json").write_text("secret", encoding="utf-8")


def test_reads_relative_text_resource(tmp_path: Path) -> None:
    """正常相对路径应返回正文，不暴露本机路径。"""
    _make_skill(tmp_path)
    reader = LocalSkillReader(directory=tmp_path)

    assert reader.read(skill_id="demo-skill", resource_path="references/FORMULAS.md") == "BMI = weight / height"


@pytest.mark.parametrize("resource_path", ["../private.json", "/private.md", "references\\FORMULAS.md", "private.json", "C:/abc.md", "references/../abc.md", "scripts/demo.txt"])
def test_rejects_unsafe_or_non_text_resource(tmp_path: Path, resource_path: str) -> None:
    """越界路径、绝对路径、Windows分隔符和非文本文件都必须拒绝。"""
    _make_skill(tmp_path)
    reader = LocalSkillReader(directory=tmp_path)

    with pytest.raises(SkillReadError):
        reader.read(skill_id="demo-skill", resource_path=resource_path)


def test_tool_exposes_only_expected_schema(tmp_path: Path) -> None:
    """工具契约应包含技能编号和资源相对路径，且不能要求模型传本机根目录。"""
    _make_skill(tmp_path)
    tool = create_read_skill_tool(reader=LocalSkillReader(directory=tmp_path))
    definition = json.dumps(convert_to_openai_tool(tool), ensure_ascii=False)
    print(definition)
    schema = json.loads(definition)["function"]["parameters"]
    assert tool.name == "read_skill"
    assert schema["required"] == ["skill_id"]
    assert schema["properties"]["resource_path"]["default"] == "SKILL.md"
    assert all(field["description"] for field in schema["properties"].values())
    assert set(schema["properties"]) == {"skill_id", "resource_path"}


@pytest.mark.parametrize("path", [None, "references/FORMULAS.md"])
def test_read_skill_output(tmp_path: Path, path: str | None) -> None:
    """省略路径应返回含头部的入口，指定路径时只返回对应的参考文本。"""
    _make_skill(tmp_path)
    tool = create_read_skill_tool(reader=LocalSkillReader(directory=tmp_path))
    arguments = {"skill_id": "demo-skill"}
    if path is not None:
        arguments["resource_path"] = path
    output = asyncio.run(tool.ainvoke(arguments))
    print(arguments, output)
    expected = path or "SKILL.md"
    assert output == {"skill_id": "demo-skill", "resource_path": expected,
                      "content": (tmp_path / "demo-skill" / expected).read_text(encoding="utf-8")}


def test_entry_opened_once_and_revalidated_on_change(tmp_path, monkeypatch):
    """入口完整读取后，附属文件不再打开同一入口；修改入口后必须重新检查头部。"""
    _make_skill(tmp_path)
    entry = tmp_path / "demo-skill" / "SKILL.md"
    reader = LocalSkillReader(directory=tmp_path)
    opened = []
    original_open = Path.open

    def track_open(path, mode="r", *args, **kwargs):
        """只记录入口读取，实际读写仍交给临时目录中的文件。"""
        if path == entry and "r" in mode:
            opened.append(path)
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", track_open)
    reader.read(skill_id="demo-skill")
    reader.read(skill_id="demo-skill", resource_path="references/FORMULAS.md")
    assert opened == [entry]
    entry.write_text("已失效", encoding="utf8")
    with pytest.raises(SkillReadError):
        reader.read(skill_id="demo-skill", resource_path="references/FORMULAS.md")
    assert len(opened) == 2
