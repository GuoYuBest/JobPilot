"""返修开发者对原轮每项缺陷的同类排查回执。"""

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, model_validator

PilotRunId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
type PilotInvestigationOutcome = Literal["fixed", "none_found", "reported"]
_CONFIG = ConfigDict(
    frozen=True,
    strict=True,
    extra="forbid",
    hide_input_in_errors=True,
    revalidate_instances="always",
)
_Line = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=256, pattern=r"^[^\p{C}\p{Zl}\p{Zp}]+$"
    ),
]


class PilotInvestigationItem(BaseModel):
    """处置针对排查出的同类问题，超出授权的发现只报告。"""

    model_config = _CONFIG
    defect_id: str
    scope: _Line
    evidence: _Line
    outcome: PilotInvestigationOutcome
    action: _Line
    verification: _Line


class PilotInvestigation(BaseModel):
    """以失败候选的开发调用号区分同一任务中重复出现的缺陷编号。"""

    model_config = _CONFIG
    developer_call_id: PilotRunId
    items: tuple[PilotInvestigationItem, ...] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def check_defect_ids(self) -> Self:
        # 测试回执也引用开发回执的编号类型，校验时再加载，避免循环导入。
        from .pilot_tester import PilotCheckIds

        ids = TypeAdapter(PilotCheckIds).validate_python(
            tuple(item.defect_id for item in self.items), strict=True
        )
        if len(set(ids)) != len(ids):
            raise ValueError("同类排查缺陷编号重复")
        return self
