"""用可控的模型回复与真实本地读取工具验证逐轮披露，不连接外部服务。"""

import json
from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from agents.materials.skill_agent import SkillAgent
from integrations.skills.local_skill_reader import LocalSkillReader
from integrations.skills.local_skill_resource_reader import LocalSkillResourceReader
from tools.skills.read_skill_resource_tool import create_read_skill_resource_tool
from tools.skills.read_skill_tool import create_read_skill_tool


def read_call(path: str, call_id: str, skill_id: str = "demo") -> AIMessage:
    """构造模型针对给定技能和路径的读取请求，调用编号用于核对返回消息。"""
    return AIMessage(content="", tool_calls=[{"name": "read_skill_resource", "id": call_id,
        "args": {"skill_id": skill_id, "resource_path": path}}])


@pytest.mark.asyncio
async def test_progressive_read(tmp_path):
    """临时目录中第二份文件只由第一份引用，模型必须先收到真实内容才能找到下一步。"""
    folder = tmp_path / "demo"
    (folder / "references").mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\nname: demo\ndescription: 测试\n---\n读 references/a.md", encoding="utf8")
    (folder / "references/a.md").write_text("references/b.md", encoding="utf8")
    (folder / "references/b.md").write_text("第二份内容", encoding="utf8")

    async def decide(messages):
        """根据最新工具返回选择文件，验证入口不含后续正文、调用编号与结果正确配对。"""
        last = messages[-1]
        if not isinstance(last, ToolMessage):
            assert "references/b.md" not in last.content
            return read_call("references/a.md", "first")
        content = json.loads(last.content)["content"]
        if last.tool_call_id == "first":
            return read_call(content, "second")
        assert last.tool_call_id == "second" and content == "第二份内容"
        return AIMessage(content="读取结束")

    model = Mock()
    model.bind_tools.return_value.ainvoke = AsyncMock(side_effect=decide)
    agent = SkillAgent(model=model, prompt="按需读取",
        entry=create_read_skill_tool(reader=LocalSkillReader(directory=tmp_path)),
        resource=create_read_skill_resource_tool(reader=LocalSkillResourceReader(directory=tmp_path)))
    paths = await agent.read_instructions("demo", "查说明")
    print("实际读取顺序", paths)
    assert paths == ["SKILL.md", "references/a.md", "references/b.md"]


@pytest.mark.asyncio
@pytest.mark.parametrize("skill,path", [("other", "references/a.md"), ("demo", "references/b.md")])
async def test_rejects_unlisted_resource(skill, path):
    """模拟跨技能或仅用户消息提及的路径，确认未经入口指引不会调用读取工具。"""
    model, entry, resource = Mock(), AsyncMock(), AsyncMock()
    entry.ainvoke.return_value = {"content": "读 references/a.md"}
    resource.name = "read_skill_resource"
    model.bind_tools.return_value.ainvoke = AsyncMock(return_value=read_call(path, "first", skill))
    agent = SkillAgent(model=model, prompt="按需读取", entry=entry, resource=resource)
    with pytest.raises(ValueError):
        await agent.read_instructions("demo", "读 references/b.md")
    resource.ainvoke.assert_not_awaited()
