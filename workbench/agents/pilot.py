"""主 Agent 的只读决策回执。"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

PilotTaskId = Annotated[
    str,
    Field(
        strict=True, min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}$"
    ),
]


class PilotDecision(BaseModel):
    """仅表达建议，不能指定执行者、命令或授权。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)
    task_id: PilotTaskId
    action: Literal["plan", "develop", "test", "review", "repair", "finish", "clarify", "stop"]
    reason: str = Field(min_length=1, max_length=512)

    @field_validator("reason")
    @classmethod
    def check_single_line(cls, value: str) -> str:
        if value != value.strip() or value.splitlines() != [value]:
            raise ValueError("必须为不含首尾空白的单行文本")
        return value
