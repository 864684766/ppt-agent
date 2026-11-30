from pydantic import BaseModel, Field

class ScheduledAction(BaseModel):
    slot: str = Field(min_length=1, max_length=40, description="此行动的日期、时段或阶段名。")
    action: str = Field(min_length=1, max_length=400, description="此时段要做的具体行动。")
    reference: int = Field(ge=1, description="从1开始的资料序号。")

class ActionSchedule(BaseModel):
    rows: list[ScheduledAction] = Field(max_length=60, description="按实际先后顺序排列的行动，依据不足时为空。")
