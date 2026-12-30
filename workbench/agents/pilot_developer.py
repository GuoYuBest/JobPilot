"""桌面原生开发 Agent 的结构化回执。"""

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from workbench.workflow.intent.execution_report import ReuseReview

from .pilot_investigation import PilotInvestigation
from .pilot_investigation import PilotRunId as PilotRunId

_LINE = r"^[^\r\n\u2028\u2029]+$"
_Summary = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1024, pattern=_LINE)
]
_Check = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512, pattern=_LINE)
]
_Path = Annotated[str, StringConstraints(min_length=1, max_length=400, pattern=_LINE)]


class PilotDeveloperReport(BaseModel):
    """实现及自检结果。报告无法证明独立验收或授予写入授权。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)
    task_id: PilotRunId
    call_id: PilotRunId
    status: Literal["ready", "blocked", "failed"]
    summary: _Summary
    changed_paths: tuple[_Path, ...] = Field(max_length=32)
    checks: tuple[_Check, ...] = Field(max_length=16)
    reuse_review: ReuseReview | None
    investigation: PilotInvestigation | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def check_report(self) -> Self:
        if self.status == "ready" and (
            not self.changed_paths or not self.checks or self.reuse_review is None
        ):
            raise ValueError("待验收回执须有代码差异、自检和复用依据")
        if len(self.changed_paths) != len({path.casefold() for path in self.changed_paths}):
            raise ValueError("开发回执中的文件路径重复")
        return self
