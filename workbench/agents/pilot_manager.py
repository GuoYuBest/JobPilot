"""桌面宿主交回 Pilot 的原生项目经理回执。"""

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .pilot import PilotTaskId

_SINGLE_LINE = r"^[^\r\n\u2028\u2029]+$"
_Summary = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=1024, pattern=_SINGLE_LINE),
]
_Item = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=512, pattern=_SINGLE_LINE),
]


class PilotManagerReport(BaseModel):
    """只有规划材料和状态，不携带工具、角色或执行授权。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)
    task_id: PilotTaskId
    status: Literal["ready", "clarify", "blocked"]
    summary: _Summary
    steps: tuple[_Item, ...] = Field(max_length=8)
    acceptance: tuple[_Item, ...] = Field(max_length=8)

    @model_validator(mode="after")
    def check_plan(self) -> Self:
        if self.status == "ready" and (not self.steps or not self.acceptance):
            raise ValueError("可提交的计划须有步骤和验收条件")
        if self.status != "ready" and (self.steps or self.acceptance):
            raise ValueError("待澄清或受阻的报告只说明缺口")
        return self
