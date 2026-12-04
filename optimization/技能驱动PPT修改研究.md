# 技能驱动 PPT 修改：资料与待验证事项

检查日期：2026-12-04。此记录是设计研究，不表示技能执行或安全隔离已经实现。

## 资料

- [LangChain Agents](https://docs.langchain.com/oss/python/langchain/agents)：`create_agent` 负责模型与工具的循环；宿主需要提供工具和执行环境。
- [LangChain Tools](https://docs.langchain.com/oss/python/langchain/tools)：模型看到工具说明与输入 Schema，实际执行在工具实现中；文档建议使用明确、结构化的工具。
- [OWASP 提示注入防护](https://cheatsheetseries.owasp.org/cheatsheets/LLM_Prompt_Injection_Prevention_Cheat_Sheet.html)：外部内容可能影响工具调用，应结合权限限制与隔离，不能仅依靠提示词。
- 项目内 `skills/ppt-master/workflows/edit-native-pptx.md`：编辑流程包括导入、规划、修改、检查和导出；部分母版对象和代理对象不能直接编辑。

## 当前差距

现有 PPT 修改通过固定字段和宿主代码处理，未提供模型执行技能流程的通用环境。`create_agent` 本身不限制文件、网络或进程访问。任务取消目前只标记状态并在后续进度边界停止；不能保证线程或子进程立即终止。任务目录可用于隔离文件命名，但不是操作系统安全沙箱。

## 验证计划

设计技能执行边界并验证进程取消、私有工作区、输出文件核验和敏感信息日志边界，再接入并移除旧编辑分支。用相同 PPT 和修改要求比较结果质量、模型调用数、耗时、失败率，并人工检查可编辑性；未完成真实运行前不声称效率、准确度或安全性达到某种标准。
