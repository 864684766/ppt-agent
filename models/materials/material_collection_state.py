"""资料收集图的进程内状态；不作为HTTP公开契约。"""

from typing import Any, TypedDict

from models.skills.skill_plan import SkillSession
from models.web.research_report import ResearchReport


class MaterialCollectionReport(TypedDict):
    """上层整合的来源报告；模型问题不表示事实核验。"""

    web: ResearchReport | None  # 网页收集报告；阶段失败前未产生时为None。
    file: dict[str, Any] | None  # FileProcessingReport字典；未提供文件或异常未产生时为None。
    source_count: int | None  # 最终要点实际引用的来源数量；图故障未能计算时为None。
    target_source_count: int  # 调用方配置的目标来源数量。
    issues: list[dict[str, Any]]  # 通用汇总模型的缺口、冲突、版本或来源问题。


class TopicMaterials(TypedDict):
    """会话内单个主题的资料快照，供后续按名称选回。"""

    prior_inputs: list[dict[str, Any]]  # 该主题的要点与引用。
    prior_outline: dict[str, Any] | None  # 该主题最近一轮生成的页面，无结果时为空。
    prior_pages: list[dict[str, Any]]  # 该主题已读网页的公开来源信息。
    file_sources: dict[str, str]  # 该主题使用过的文件编号与文件名。


class MaterialCollectionState(TypedDict):
    """图节点通过字典读写状态，原始附件只保存在当前进程检查点。"""

    question: str  # 用户需求，澄清时含原问题和追问。
    user_message: str  # 本轮自由输入，用于核对用户原文，点选卡片时为空。
    last_chat_exchange: str  # 最近普通对话的用户问题与助手答复摘录，用于解释简短确认。
    prior_topic: str  # 当前使用的主题名称，首轮或尚未确定时为空。
    topic_materials: dict[str, "TopicMaterials"]  # 旧主题名到资料快照的映射，供显式点回时使用。
    prior_outline: dict[str, Any] | None  # 最近一版已有大纲；明确追加计划时复用原页。
    prior_inputs: list[dict[str, Any]]  # 跨轮累计的资料及本轮已确认的对话正文和引用；不包含文件字节或网页原文。
    prior_pages: list[dict[str, Any]]  # 之前已读网页的公开来源元数据，用于跨轮还原引用。
    file_sources: dict[str, str]  # 累计文件来源编号与文件名，用于区分多个附件的块编号。
    file_source_id: str | None  # 本轮附件来源编号；无新附件时为空。
    allow_web: bool | None  # False明确禁止联网；None由需求分析判断。
    analysis: dict[str, Any] | None  # 最近一次需求分析结果，失败时不包含计划。
    question_kind: str | None  # clarification 澄清、materials 资料不足、skill_permission 技能授权。
    skill_session: SkillSession | None  # 本轮待执行计划，未规划或处理完成时为空。
    skill_permissions: dict[str, Any]  # 当前请求提交的权限快照，恢复时替换，不从上一轮继承。
    skill_report: str | None  # 本轮已保存的报告相对路径，未写入时为空。
    use_current: bool  # 用户已明确选择现有资料时为True；允许在资料不足时形成大纲。
    file_name: str | None  # 可选附件文件名；没有附件时为None。
    file_content: bytes | None  # 附件字节，仅内存；不写日志或对外返回。
    target_count: int  # 搜索阶段的收集目标，不是交付大纲的最低来源数。
    web: dict[str, Any] | None  # 网页流程结果，包含提炼要点和报告。
    file: dict[str, Any] | None  # 单文件提炼结果；没有附件时为None。
    summary: dict[str, Any] | None  # 通用汇总；无要点或失败时为None。
    skill_inputs: list[dict[str, Any]]  # 本轮根据技能说明组织的要点及引用，供汇总节点与既有要点合并。
    summary_inputs: list[dict[str, Any]]  # 汇总输入及来源，供还原引用。
    outline: dict[str, Any] | None  # 生成成功的分页大纲；未生成或失败时为None。
    outline_error: str | None  # 最终汇总及大纲生成失败的安全分类；未失败时为None。
    status: str  # running/completed/awaiting_user/interrupted/needs_materials/cancelled。
    message: str  # 给调用方的状态说明，不包含异常原文。
    report: MaterialCollectionReport | None  # 来源阶段报告、数量和内容问题。
    waiting_question: dict[str, Any] | None  # 预先生成的问题，供ask_user恢复时使用。
