"""编排器到角色的单次输入。只校验本轮投影，原始回执、工具和权限均不在其中。"""

from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, model_validator

from workbench.agents import Role
from workbench.agents.role_agents import RolePhase
from workbench.tools.execution_evidence import supports_preflight

from .execution_report import CallSite, validate_call_sites
from .handoff import project_material
from .task_state import PlanRework, TaskState
from .work_plan import DEVELOPERS, CodeDefect, Priority, RequirementDocument


class _Input(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class AnalysisInput(_Input):
    roles: tuple[Role, ...]
    optional: tuple[Role, ...] = ()


type BreakdownCorrectionReason = Literal[
    "纠正分派角色，遵守以下原授权角色范围", "纠正验收案例覆盖及文档定位编号"
]


class BreakdownCorrection(_Input):
    """初始拆分校验未通过时，仅回传宿主确认的约束。"""

    reason: BreakdownCorrectionReason
    case_ids: tuple[PositiveInt, ...]
    location_count: int = Field(ge=0)


class BreakdownInput(AnalysisInput):
    document: RequirementDocument
    plan_rework: PlanRework | None = None
    preflight_roles: tuple[Role, ...] = ()
    preflight_case_ids: tuple[PositiveInt, ...] = ()
    host_delivery_case_ids: tuple[PositiveInt, ...] = ()
    breakdown_correction: BreakdownCorrection | None = None


class _Hint(_Input):
    item: str
    end_line: PositiveInt | None = None
    interface: str | None = None


class _PlanHint(_Hint):
    kind: Literal["实现", "调用", "用例"]


class _Document(_Input):
    goal: str
    scope: str
    acceptance: str
    reverse: str = ""
    counterexample: str
    conflict: str = ""
    feasibility: str
    locations: list[_PlanHint] = Field(default_factory=list, max_length=3)


class _Criteria(_Input):
    title: str | None = None
    title_ref: Literal["document.goal"] | None = None
    role: Role
    acceptance: str | None = None
    acceptance_ref: str | None = None
    case_ids: tuple[PositiveInt, ...] = ()

    @model_validator(mode="after")
    def check_references(self) -> Self:
        if bool(self.title) == bool(self.title_ref) or bool(self.acceptance) == bool(
            self.acceptance_ref
        ):
            raise ValueError("标题与验收条件各须给出原文或唯一引用")
        return self


class _Task(_Criteria):
    priority: Priority
    depends_on: tuple[PositiveInt, ...] = Field(alias="dependsOn")


class _ChangeSet(_Input):
    id: PositiveInt
    locations: list[_Hint | _PlanHint] = Field(default_factory=list, max_length=3)
    changed_paths: tuple[str, ...] = ()
    head_hunks: tuple[str, ...] = ()
    calls: tuple[CallSite, ...] = Field(default_factory=tuple, max_length=3)

    @model_validator(mode="after")
    def _check_calls(self) -> Self:
        validate_call_sites(self.calls, len(self.locations))
        return self


class _Development(_Criteria, _ChangeSet):
    """独立验证只能获取目标、验收要求和定位。"""


class _Dependency(_ChangeSet):
    change: str | None = None
    change_ref: str | None = None
    verification: str | None = None
    verification_ref: str | None = None


class _Fix(_Input):
    change: str
    verification: str
    passed: Literal[True]
    root_cause: str


class _History(_Input):
    round: PositiveInt
    problems: list[str]
    omitted: int = Field(ge=0)
    fix: _Fix


class TaskInput(_Input):
    document: _Document
    id: PositiveInt
    task: _Task


class DevelopmentInput(TaskInput):
    dependencies: list[_Dependency] = Field(default_factory=list)
    requires_preflight: bool = False


class RepairInput(DevelopmentInput):
    round: PositiveInt
    defects: list[CodeDefect] = Field(min_length=1)
    repair_history: list[_History] = Field(default_factory=list)


class IndependentTestInput(TaskInput):
    development: list[_Development] = Field(min_length=1)


class _TestEvidence(_Input):
    id: PositiveInt
    verified_targets: tuple[str, ...] = ()
    tests_passed: PositiveInt | None = None
    frontend_passed: bool | None = None

    @model_validator(mode="after")
    def check_evidence(self) -> Self:
        has_python = not self.model_fields_set.isdisjoint(("verified_targets", "tests_passed"))
        has_frontend = "frontend_passed" in self.model_fields_set
        if (
            (has_python and not (self.verified_targets and self.tests_passed))
            or (has_frontend and self.frontend_passed is not True)
            or not (has_python or has_frontend)
        ):
            raise ValueError("审查交接至少需要一种已签收的独立测试凭据")
        return self


class ReviewInput(_Input):
    document: _Document
    development: list[_Development] = Field(min_length=1)
    verification: list[_TestEvidence] = Field(default_factory=list)


def prepare_input(
    state: TaskState,
    role: Role,
    phase: RolePhase | None,
    roles: tuple[Role, ...],
    optional: frozenset[Role],
    *,
    breakdown_correction: BreakdownCorrection | None = None,
    simple_planning: bool = False,
) -> dict[str, object] | None:
    """只允许调用方指定角色与阶段，输入从本轮状态重新投影，不接收外部字典。"""
    if simple_planning:
        if (
            role is not Role.PROJECT_MANAGER
            or phase != "document"
            or state.status != "ready"
            or state.phase != "intent"
            or state.dispatch_runs
            or breakdown_correction is not None
        ):
            raise ValueError("最小规划只允许项目经理接收新的原任务")
        return AnalysisInput(roles=roles).model_dump(exclude_defaults=True)
    if breakdown_correction is not None and (
        role is not Role.PROJECT_MANAGER
        or phase != "breakdown"
        or state.status != "unconfirmed"
        or state.breakdown is not None
    ):
        raise ValueError("仅允许项目经理修订尚未定稿的拆分")
    if phase is None:
        if state.breakdown:
            raise ValueError("已有计划不允许直接调用")
        return None
    if phase in ("document", "breakdown"):
        rework = state.plan_rework
        revising = (
            phase == "breakdown"
            and state.status == "ready"
            and rework is not None
            and rework.original == state.breakdown
            and rework.completed_ids == state.completed_ids
        )
        if role != Role.PROJECT_MANAGER or (phase != state.phase and not revising):
            raise ValueError("规划阶段不符")
        candidates = tuple(r for r in roles if r in optional)
        if phase == "document":
            if not candidates:
                return None
            return AnalysisInput(roles=roles, optional=candidates).model_dump()
        assert state.document is not None
        return BreakdownInput(
            roles=roles,
            optional=candidates,
            document=state.document,
            plan_rework=rework if revising else None,
            preflight_roles=tuple(candidate for candidate in roles if supports_preflight(candidate))
            if revising
            else (),
            preflight_case_ids=tuple(sorted(state.document.preflight_cases))
            if revising or breakdown_correction is not None
            else (),
            host_delivery_case_ids=state.document.host_delivery_cases,
            breakdown_correction=breakdown_correction,
        ).model_dump(by_alias=True, exclude={"document": {"cases"}}, exclude_defaults=True)
    if (role, phase) != state.next_assignment() or (
        role != Role.CODE_REVIEWER and role not in roles
    ):
        raise ValueError("角色或阶段与当前授权计划不符")
    material = project_material(state)
    data: TaskInput | ReviewInput
    if phase == "review":
        data = ReviewInput.model_validate(material)
    elif phase == "test":
        data = IndependentTestInput.model_validate(material)
    elif phase == "repair":
        data = RepairInput.model_validate(material)
        if data.round != state.repair_rounds + 1 or any(d.task_id != data.id for d in data.defects):
            raise ValueError("返修仅接收当前任务本轮缺陷")
    elif role in DEVELOPERS:
        data = DevelopmentInput.model_validate(material)
    else:
        data = TaskInput.model_validate(material)
    if isinstance(data, TaskInput) and (data.id != state.task_id or data.task.role != role):
        raise ValueError("任务与计划不符")
    if (
        isinstance(data, DevelopmentInput)
        and tuple(d.id for d in data.dependencies) != data.task.depends_on
    ):
        raise ValueError("交接必须且只能包含直接依赖")
    if isinstance(data, IndependentTestInput | ReviewInput):
        assert state.breakdown
        if tuple(d.id for d in data.development) != state.breakdown.developer_ids:
            raise ValueError("独立验证范围与原计划不符")
    # 保留原始字段顺序，避免重排已验证的相同材料导致前缀缓存失效。
    return material
