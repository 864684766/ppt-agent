"""选定技能后才规划附属操作，模型不能直接授予权限。"""

import json
import re

from validators.skills.resource_path_validator import validate_resource_path

from langchain_core.language_models import BaseChatModel

from diagnostics.operation_logging import log_operation
from domain.skills.skill_operations import CALCULATOR, SIGNATURES, check_call
from models.skills.skill_plan import SkillPlan


class SkillPlanner:
    """只为有可用操作或文本引用的技能增加一次模型请求。"""

    def __init__(self, model: BaseChatModel, prompt: str) -> None:
        """model 由运行时共享，prompt 是规划规则。json_mode 负责解析，业务范围另行核对。"""
        self._planner = model.with_structured_output(SkillPlan, method="json_mode")
        self._prompt = prompt

    @log_operation("agent.SkillPlanner.plan")
    async def plan(self, skill_id: str, instructions: str, question: str) -> SkillPlan:
        """用已选编号、入口说明和用户要求生成计划。未登记操作或说明外资源会中断计划。"""
        signatures = SIGNATURES if skill_id == CALCULATOR else {}
        if not signatures and not any(prefix in instructions for prefix in ("references/", "templates/")):
            return SkillPlan()
        request = json.dumps({"用户要求": question, "技能说明": instructions, "可用操作": signatures}, ensure_ascii=False)
        plan = await self._planner.ainvoke([("system", self._prompt), ("human", request)])
        if not isinstance(plan, SkillPlan) or (plan.save_report and not plan.calls):
            raise ValueError("技能计划无效。")
        for call in plan.calls:
            check_call(skill_id, call)
        for path in plan.resources:
            validate_resource_path(path)
            # 路径需作为完整引用出现，不能只截取另一个文件名的一部分申请权限。
            if not re.search(r"(?<![\w./-])" + re.escape(path) + r"(?![\w/-])", instructions):
                raise ValueError("技能未声明此资源。")
        return plan
