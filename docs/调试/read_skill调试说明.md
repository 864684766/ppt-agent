# read_skill 调试说明

意图分析时模型直接请求 read_skill，宿主执行后停止。每次返回 skill_id、resource_path 和 content，不执行脚本。

| 调用 | 预期结果 |
| --- | --- |
| `{"skill_id":"flyai"}` | 返回含 YAML 头部的 SKILL.md |
| `{"skill_id":"flyai","resource_path":"references/search-flight.md"}` | 独立工具可读取，当前聊天在执行前拒绝 |

在 agents/materials/request_analysis_agent.py 的 _load_skill 检查目录编号与路径。主 Agent 只允许一个入口请求。integrations/skills/local_skill_reader.py 校验路径与链接。独立工具可读取 references 或 templates 下的 md、txt，单份最多 64 KiB。

```powershell
uv run --locked --no-sync python -m pytest -s tests/test_skill_reader.py tests/test_skill_activation.py
```

离线验证使用临时目录和模型替身。真实模型验收见[接口调试说明](接口调试说明.md#技能重建第一步)。
