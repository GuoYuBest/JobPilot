"""验收场景。测试者只描述行为，宿主独立选择并指定批准检查编号。"""

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .pilot_developer import PilotRunId
from .pilot_tester import PilotCheckId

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
        strip_whitespace=True, min_length=1, max_length=120, pattern=r"^[^\p{C}\p{Zl}\p{Zp}]+$"
    ),
]


class PilotScenario(BaseModel):
    model_config = _CONFIG
    criterion: Annotated[str, StringConstraints(pattern=r"^A[1-8]$")]
    kind: Literal["normal", "boundary", "failure"]
    when: _Line
    action: _Line
    expected: _Line


class PilotScenarioDesign(BaseModel):
    """原生测试角色的提案，不接受检查编号或执行参数。"""

    model_config = _CONFIG
    task_id: PilotRunId
    call_id: PilotRunId
    cases: tuple[PilotScenario, ...] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def check_cases(self) -> Self:
        if any(case.kind == "normal" for case in self.cases) or len(
            {(case.when, case.action, case.expected) for case in self.cases}
        ) != len(self.cases):
            raise ValueError("独立设计须为不重复的边界或失败场景")
        return self


class PilotScenarioMatrix(BaseModel):
    """先列宿主场景，再按选中序号引用原提案，逐行指定行为检查。"""

    model_config = _CONFIG
    design: PilotScenarioDesign
    # 下限和行数由开工时的原批准条件确定，先列出具体缺失场景。
    selected: tuple[Annotated[int, Field(ge=1, le=8)], ...] = Field(max_length=8)
    cases: tuple[PilotScenario, ...] = Field(max_length=31)
    check_ids: tuple[PilotCheckId, ...] = Field(max_length=32)

    @model_validator(mode="after")
    def check_selection(self) -> Self:
        if len(set(self.selected)) != len(self.selected) or max(self.selected, default=0) > len(
            self.design.cases
        ):
            raise ValueError("须按原测试提案选择不重复的场景序号")
        excluded = {
            (case.when, case.action, case.expected)
            for i, case in enumerate(self.design.cases, 1)
            if i not in self.selected
        }
        if any((c.when, c.action, c.expected) in excluded for c in self.cases):
            raise ValueError("未选中的测试提案不能作为宿主场景进入矩阵")
        return self

    def scenarios_for(self, check_id: str) -> tuple[PilotScenario, ...]:
        return tuple(
            case for key, case in zip(self.check_ids, self.rows(), strict=True) if key == check_id
        )

    def rows(self) -> tuple[PilotScenario, ...]:
        return self.cases + tuple(self.design.cases[i - 1] for i in self.selected)

    def verify_coverage(self, task_id: str, count: int) -> None:
        if self.design.task_id != task_id:
            raise ValueError("测试提案与原任务不符")
        if not 1 <= count <= 8:
            raise ValueError("须提供原规划中的验收条件数量")
        criteria = {f"A{i + 1}" for i in range(count)}
        rows = self.rows()
        if any(case.criterion not in criteria for case in rows):
            raise ValueError("场景引用了未批准的验收项")
        if len({(case.when, case.action, case.expected) for case in rows}) != len(rows):
            raise ValueError("同一场景不可重复计入覆盖")
        chosen = {self.design.cases[i - 1].criterion for i in self.selected}
        missing = [
            f"{label} {kind}"
            for label in sorted(criteria)
            for kind in ("normal", "boundary", "failure")
            if not any(c.criterion == label and c.kind == kind for c in rows)
        ]
        missing.extend(f"{label} 独立异常" for label in sorted(criteria - chosen))
        if missing:
            raise ValueError("开工场景缺失：" + "、".join(missing))
        if len(self.check_ids) < len(rows):
            unbound = [f"{c.criterion} {c.kind}" for c in rows[len(self.check_ids) :]]
            raise ValueError("以下场景缺少行为检查编号：" + "、".join(unbound))
        if len(self.check_ids) > len(rows):
            raise ValueError("行为检查编号多于验收场景")
