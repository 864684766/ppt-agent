"""宿主维护可选操作及参数语法。技能包不能通过自己的说明扩大权限。"""

import re

from models.skills.skill_plan import SkillCall

# 变更脚本后必须复核源码再更新摘要。统一换行以支持 Windows 和 Linux 检出。
CALCULATOR = "fitness-nutrition"
SCRIPT = "scripts/body_calc.py"
DIGEST = "bd0c239f2f433928b4b316e1fffc61871ccb9e65c76f6a1f3de8e6fd74817738"
# 每行是一种合法的位置参数组合，同时用于给规划模型展示参数含义。
SIGNATURES = {
    "bmi": ["weight_kg height_cm"],
    "tdee": ["weight_kg height_cm age sex activity"],
    "1rm": ["weight_kg reps"],
    "macros": ["tdee_kcal goal"],
    "bodyfat": ["M neck_cm waist_cm height_cm", "F neck_cm waist_cm hip_cm height_cm"],
}
# 卡片展示用户能核对的中文名称和单位，传给脚本时仍保持登记的参数顺序。
_LABELS = {"weight_kg": "重量（公斤）", "height_cm": "身高（厘米）", "age": "年龄（岁）",
           "sex": "性别", "activity": "活动等级", "reps": "重复次数", "goal": "目标",
           "neck_cm": "颈围（厘米）", "waist_cm": "腰围（厘米）", "hip_cm": "臀围（厘米）",
           "tdee_kcal": "每日能量消耗（千卡）", "M": "性别", "F": "性别"}
_PATTERNS = {"age": "[1-9][0-9]{0,2}", "sex": "[MF]", "activity": "[1-5]",
             "reps": "[1-9]|[12][0-9]|3[0-6]", "goal": "cut|maintain|bulk", "M": "M", "F": "F"}


def check_call(skill_id: str, call: SkillCall) -> str:
    """用已选目录编号和模型申请匹配签名，返回供用户核对的参数说明，失败拒绝整项。"""
    if skill_id != CALCULATOR:
        raise ValueError("该技能没有已审核脚本。")
    for signature in SIGNATURES.get(call.operation, []):
        fields = signature.split()
        if len(fields) != len(call.arguments):
            continue
        # 限定枚举或正十进制数，不允许路径、选项、表达式和非有限浮点数。
        pairs = list(zip(fields, call.arguments, strict=True))
        if all(re.fullmatch(_PATTERNS[name], value) if name in _PATTERNS
               else re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,6})?", value) and float(value) > 0
               for name, value in pairs):
            return "，".join(f"{_LABELS[name]}={value}" for name, value in pairs)
    raise ValueError("技能操作或参数与登记不符。")
