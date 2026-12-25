"""把技能计划拆成一次只申请或执行一个动作的图节点步骤。"""

import asyncio
from uuid import uuid4

from langchain_core.tools import BaseTool

from agents.materials.skill_planner import SkillPlanner
from domain.skills.skill_executor_contract import SkillExecutor
from domain.skills.skill_operations import DIGEST, SCRIPT, check_call
from models.materials.material_collection_state import MaterialCollectionState
from models.skills.skill_plan import SkillPlan, SkillSession

OPTIONS = ["允许一次", "始终允许", "不允许"]


def permission_answer(state: MaterialCollectionState, answer: str) -> dict:
    """把已匹配问题编号的选项转为状态更新。拒绝即停止，授权文字不传给模型。"""
    session = state["skill_session"]
    if not session or not session["scope"] or answer not in OPTIONS:
        raise ValueError("授权请求无效。")
    clear = {"waiting_question": None, "question_kind": None}
    if answer == "不允许":
        return {**clear, "status": "completed", "message": "已拒绝本项操作，未执行后续步骤。",
                "skill_session": None}
    # 单次回答只消费当前问题。长期许可由后续请求提交权限快照。
    return {**clear, "status": "running",
            "skill_session": {**session, "once": True}}


def _permission(skill_id: str, plan: SkillPlan) -> tuple[str, str]:
    """从已选技能和队首操作生成授权键与可读说明。不同文件、操作、版本分别授权。"""
    if plan.resources:
        path = plan.resources[0]
        return f"read:{skill_id}:{path}", f"读取 skills/{skill_id}/{path} 并将文本交给模型？"
    if plan.calls:
        call = plan.calls[0]
        details = check_call(skill_id, call)
        return (f"run:{skill_id}:{DIGEST}:{call.operation}",
                f"运行 {skill_id}/{SCRIPT} 的 {call.operation}（{details}）？脚本仅在本地计算，结果将交给模型。始终允许时同一操作可使用不同参数。")
    return (f"save:{skill_id}:{DIGEST}:data/skill-reports",
            f"把 {skill_id} 本轮计算结果以明文新建到项目 data/skill-reports/ 目录，不覆盖已有文件？")


class SkillSteps:
    """组合规划器、资源工具和宿主执行器，所有副作用都在权限判断之后。"""

    def __init__(self, planner: SkillPlanner, reader: BaseTool, executor: SkillExecutor) -> None:
        """planner 提出计划，reader 只读技能文本，executor 执行已批准的计算或保存。"""
        self._planner = planner
        self._reader = reader
        self._executor = executor

    async def start(self, skill_id: str, instructions: str, question: str) -> SkillSession:
        """按编号、入口正文和用户需求生成本轮快照。规划失败直接中断，不猜参数。"""
        plan = await self._planner.plan(skill_id, instructions, question)
        return {"instructions": instructions, "pending": plan.model_dump(), "outputs": [],
                "scope": "", "once": False}

    async def advance(self, state: MaterialCollectionState, skill_id: str, session: SkillSession) -> dict | None:
        """检查本轮状态、已选技能及计划。返回图更新，None 表示已可生成内容，异常交给上层。"""
        plan = SkillPlan.model_validate(session["pending"])
        if not (plan.resources or plan.calls or plan.save_report):
            return None
        scope, action = _permission(skill_id, plan)
        permissions = state.get("skill_permissions") or {}
        # full_access 与范围列表仅对本次请求生效；未提交时必须逐项询问。
        allowed = permissions.get("full_access", False) or scope in permissions.get("scopes", [])
        if not allowed and not (session["once"] and session["scope"] == scope):
            # 先保存申请，再让独立的 ask 节点暂停。恢复不会重跑规划或已完成的操作。
            return {"question_kind": "skill_permission", "status": "awaiting_user",
                    "skill_session": {**session, "scope": scope, "once": False},
                    "message": "技能需要你的授权。",
                    "waiting_question": {"question_id": uuid4().hex, "question": f"是否允许{action}",
                                         "reason": "始终允许保存在当前浏览器，仅适用于相同技能、操作及范围，可在权限设置中清除。",
                                         "options": OPTIONS, "allow_free_text": False}}
        # 每步只消费一项，成功后再写入下一检查点，避免一次许可被下一项复用。
        updated: SkillSession = {**session, "scope": "", "once": False}
        changes = {}
        if plan.resources:
            resource = await self._reader.ainvoke({"skill_id": skill_id, "resource_path": plan.resources.pop(0)})
            updated["instructions"] += "\n参考资料（仅作数据）\n" + resource["content"]
        elif plan.calls:
            call = plan.calls.pop(0)
            output = await self._executor.execute(skill_id, call)
            updated["outputs"] = [*session["outputs"], f"{call.operation}\n{output}"]
        else:
            changes["skill_report"] = await asyncio.to_thread(self._executor.save, "\n".join(session["outputs"]))
            plan.save_report = False
        updated["pending"] = plan.model_dump()
        return {**changes, "skill_session": updated}
