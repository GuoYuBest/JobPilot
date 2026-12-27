"""需求先定稿再拆分。文档和计划均为只读材料，不能授予执行权限。"""

import re
from functools import cached_property
from graphlib import CycleError, TopologicalSorter
from heapq import heappop, heappush
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, WithJsonSchema, model_validator
from pydantic.json_schema import SkipJsonSchema
from pydantic_core import PydanticCustomError

from workbench.agents import ROUTABLE_ROLES, Role
from workbench.logger.workflow_progress import MAX_TASKS

from .dispatch import DispatchPlan
from .execution_report import CodeLocation, Evidence, ReuseReview, require_output_fields

DEVELOPERS = frozenset((Role.FRONTEND_DEVELOPER, Role.BACKEND_DEVELOPER))
MAX_REPAIR_ROUNDS = 3

_CONFIG = ConfigDict(
    frozen=True,
    extra="forbid",
    strict=True,
    hide_input_in_errors=True,
    str_strip_whitespace=True,
    str_max_length=1024,
)


class PlanLocation(CodeLocation):
    kind: Literal["实现", "调用", "用例"]


class AcceptanceCase(BaseModel):
    """需求中的可观察行为，不包含执行指令或权限。"""

    model_config = ConfigDict(**_CONFIG, str_min_length=1, json_schema_extra=require_output_fields)
    kind: Literal["normal", "boundary", "failure"]
    when: Evidence
    expected: Evidence
    requires_preflight: bool = Field(default_factory=bool, exclude_if=lambda value: not value)
    verification_phase: SkipJsonSchema[Literal["host_delivery"] | None] = Field(
        default_factory=lambda: None, exclude_if=lambda value: value is None
    )


class _DailyAcceptanceCase(AcceptanceCase):
    """日常受管开发可显式把构建后的现场检查交给宿主。"""

    verification_phase: Literal["host_delivery"] | None = Field(
        default_factory=lambda: None, exclude_if=lambda value: value is None
    )


_CASE_LABELS = {"normal": "正常", "boundary": "边界", "failure": "失败"}


def _validate_cases(cases: tuple[AcceptanceCase, ...], *, is_ready: bool) -> None:
    if is_ready:
        kinds = {case.kind for case in cases}
        if "normal" not in kinds or not kinds.intersection({"boundary", "failure"}):
            raise PydanticCustomError(
                "acceptance_coverage", "需求须覆盖正常场景及至少一种边界或失败场景"
            )
    if len({case.when for case in cases}) != len(cases):
        raise PydanticCustomError("duplicate_condition", "相同条件须合并预期结果，存在冲突时先澄清")


def _render_cases(cases: tuple[AcceptanceCase, ...]) -> str:
    return "\n".join(
        f"{index}. [{_CASE_LABELS[case.kind]}] {case.when} → {case.expected}"
        for index, case in enumerate(cases, 1)
    )


class _RequirementFields[Acceptance](BaseModel):
    """分析时使用结构化案例，定稿后沿用任务库和人工确认接口的文本字段。"""

    model_config = _CONFIG
    verdict: Literal["ready", "clarify", "blocked"]
    goal: str
    scope: str
    acceptance: Acceptance
    questions: str
    reverse: str
    counterexample: str
    conflict: str
    feasibility: str


class RequirementDocument(_RequirementFields[str]):
    """冲突、问题与可行性须在拆分之前核对。"""

    locations: tuple[PlanLocation, ...] = Field(
        default_factory=tuple, max_length=3, exclude_if=lambda value: not value
    )
    cases: tuple[AcceptanceCase, ...] = Field(
        default_factory=tuple, exclude_if=lambda value: not value
    )

    @property
    def case_ids(self) -> tuple[int, ...]:
        return tuple(range(1, len(self.cases) + 1))

    @property
    def preflight_cases(self) -> frozenset[int]:
        return frozenset(i for i, case in enumerate(self.cases, 1) if case.requires_preflight)

    @property
    def host_delivery_cases(self) -> tuple[int, ...]:
        return tuple(
            i for i, case in enumerate(self.cases, 1) if case.verification_phase == "host_delivery"
        )

    def location_hints(self) -> tuple[str, tuple[PlanLocation, ...]]:
        """旧定位要么保留整组原序号，要么保留原文。不能因坏行或重复项挪动编号。"""
        text = self.feasibility
        if self.locations:
            return text, self.locations
        lines = text.split("\n")
        hints: list[PlanLocation] = []
        while len(lines) > 1 and "|" in lines[-1]:
            match = re.fullmatch(
                r"(实现|调用|用例)\|([^|]+)\|([^|]+)"
                r"(?:\|([1-9][0-9]{0,9})(?:-([1-9][0-9]{0,9}))?)?",
                lines.pop().removesuffix("\r"),
            )
            if not match or len(hints) == 3:
                return text, ()
            kind, path, symbol, start, end = match.groups()
            try:
                hints.append(
                    PlanLocation.model_validate(
                        {
                            "kind": kind,
                            "path": path,
                            "symbol": symbol,
                            "line": int(start) if start else None,
                            "end_line": int(end) if end else None,
                            "interface": None,
                        }
                    )
                )
            except ValueError:
                return text, ()
        if not hints or any("|" in line for line in lines):
            return text, ()
        return "\n".join(lines).removesuffix("\r"), tuple(reversed(hints))

    @model_validator(mode="after")
    def validate_evidence(self) -> Self:
        if self.cases:
            _validate_cases(self.cases, is_ready=self.verdict == "ready")
            if _render_cases(self.cases) != self.acceptance:
                raise ValueError("验收案例与原文编号不一致")
            if any(case.verification_phase and case.requires_preflight for case in self.cases):
                raise ValueError("交付时验收的案例不能同时要求开工签收")
        if self.verdict != "ready":
            if not self.questions:
                raise ValueError("请列出待澄清或阻塞事项")
            return self
        evidence = self.model_dump(exclude={"verdict", "questions", "locations", "cases"})
        if self.questions or any(
            value.casefold() in {"", "-", "n/a", "todo", "null", "待补充", "未核对", "未知"}
            for value in evidence.values()
        ):
            raise ValueError("待澄清或缺少验证依据，不能拆分")
        return self


Priority = Literal["P0", "P1", "P2"]


class SingleDelivery(BaseModel):
    """单一交付物的建议，不决定授权或执行角色。"""

    model_config = _CONFIG
    dispatch: DispatchPlan
    role: Literal[Role.FRONTEND_DEVELOPER, Role.BACKEND_DEVELOPER]
    priority: Priority


class RequirementAnalysis(_RequirementFields[tuple[AcceptanceCase, ...]]):
    """验收案例与单项交付建议。"""

    model_config = ConfigDict(json_schema_extra=require_output_fields)
    locations: tuple[PlanLocation, ...] = Field(default_factory=tuple, max_length=3)
    single_delivery: SingleDelivery | None

    @model_validator(mode="after")
    def validate_cases(self) -> Self:
        _validate_cases(self.acceptance, is_ready=self.verdict == "ready")
        return self

    def to_document(self, *, allow_host_delivery: bool = False) -> RequirementDocument:
        """所有新分析一律保留案例边界，旧任务直接加载定稿文档。"""
        fields = self.model_dump(exclude={"acceptance", "single_delivery"})
        fields["acceptance"] = _render_cases(self.acceptance)
        cases = []
        for case in self.acceptance:
            if case.verification_phase:
                timing = (
                    {"requires_preflight": False}
                    if allow_host_delivery
                    else {"verification_phase": None}
                )
                case = case.model_copy(update=timing)
            cases.append(case)
        fields["cases"] = tuple(cases)
        return RequirementDocument.model_validate(fields)


class DailyRequirementAnalysis(RequirementAnalysis):
    """只在日常受管规划的模型契约中暴露交付时序字段。"""

    acceptance: tuple[_DailyAcceptanceCase, ...]


def _check_case_ids(numbers: tuple[int, ...]) -> tuple[int, ...]:
    if len(set(numbers)) != len(numbers):
        raise ValueError("验收案例编号重复")
    return numbers


_CaseIds = Annotated[tuple[Annotated[int, Field(ge=1)], ...], AfterValidator(_check_case_ids)]


class WorkTask(BaseModel):
    """任务不能携带编号、执行权限、关联请求或完成状态。"""

    model_config = ConfigDict(
        **_CONFIG,
        str_min_length=1,
        serialize_by_alias=True,
        json_schema_extra=require_output_fields,
    )
    title: str
    role: Annotated[Role, WithJsonSchema({"type": "string", "enum": list(ROUTABLE_ROLES)})]
    priority: Priority
    depends_on: tuple[int, ...] = Field(alias="dependsOn")
    acceptance: str
    case_ids: _CaseIds = Field(default_factory=tuple, exclude_if=lambda value: not value)


class TaskBreakdown(BaseModel):
    """每个任务对应一次独立调用，限制单次建议的规模，拒绝重复分派。"""

    model_config = _CONFIG
    dispatch: DispatchPlan
    tasks: tuple[WorkTask, ...] = Field(min_length=1, max_length=MAX_TASKS)

    @classmethod
    def from_single_delivery(
        cls,
        document: RequirementDocument,
        suggestion: SingleDelivery,
        roles: tuple[Role, ...],
        optional: frozenset[Role] = frozenset(),
    ) -> Self | None:
        """单项建议和完整计划共用角色范围校验，保留全部验收条件。"""
        if document.verdict != "ready":
            return None
        proposal = cls(
            dispatch=suggestion.dispatch,
            tasks=(
                WorkTask(
                    title=document.goal,
                    role=suggestion.role,
                    priority=suggestion.priority,
                    dependsOn=(),
                    acceptance=document.acceptance,
                    case_ids=document.case_ids,
                ),
                WorkTask(
                    title="独立验证全部验收条件并检查回归",
                    role=Role.TEST_ENGINEER,
                    priority=suggestion.priority,
                    dependsOn=(1,),
                    acceptance=document.acceptance,
                    case_ids=document.case_ids,
                ),
            ),
        )
        return proposal if proposal.matches_roles(roles, optional) else None

    def check_coverage(self, document: RequirementDocument) -> None:
        """只按文档中的稳定编号核对。多项可共享案例，开发和测试分别覆盖全部。"""
        expected = set(document.case_ids)
        if expected or document.locations:
            count = len(document.location_hints()[1])
            if any(
                number > count
                for assignment in self.dispatch.assignments
                for number in assignment.locations
            ):
                raise ValueError("任务引用的文档定位编号越界")
        if not expected and all(not task.case_ids for task in self.tasks):
            return
        if any(not task.case_ids for task in self.tasks):
            raise ValueError("任务缺少关联验收案例")
        for group in (self.developer_ids, self.test_ids):
            if group and {case for i in group for case in self.tasks[i - 1].case_ids} != expected:
                raise ValueError("任务引用未知案例或未覆盖全部验收案例")

    @cached_property
    def developer_ids(self) -> tuple[int, ...]:
        return tuple(i for i in self.task_order if self.tasks[i - 1].role in DEVELOPERS)

    @cached_property
    def test_ids(self) -> tuple[int, ...]:
        return tuple(i for i in self.task_order if self.tasks[i - 1].role == Role.TEST_ENGINEER)

    def matches_roles(
        self, roles: tuple[Role, ...], optional: frozenset[Role] = frozenset()
    ) -> bool:
        """不能重排已保存的计划，否则旧回执可能对应到另一项任务。"""
        chosen = {task.role for task in self.tasks}
        removable = optional & DEVELOPERS if self.developer_ids else frozenset()
        return set(roles) - removable <= chosen <= set(roles)

    @model_validator(mode="after")
    def validate_tasks(self) -> Self:
        if len({(task.role, task.title.casefold()) for task in self.tasks}) != len(self.tasks):
            raise ValueError("同一角色的任务不能重名")
        if not self.test_ids:
            raise ValueError("计划缺少测试项")
        developers = set(self.developer_ids)
        if any(not developers.issubset(self.tasks[test - 1].depends_on) for test in self.test_ids):
            raise ValueError("独立测试必须依赖全部开发项")
        if self.task_order != self.developer_ids + self.test_ids:
            raise ValueError("任务只允许开发和测试角色")
        ids = sorted(item.task_id for item in self.dispatch.assignments)
        if ids != list(range(0 if self.developer_ids else 1, len(self.tasks) + 1)):
            raise ValueError("各任务和必要的审查须各指派一次")
        workers = self.developer_ids or self.test_ids
        if (self.dispatch.strategy == "single") != (len(workers) == 1):
            raise ValueError("单项策略与任务数量不符")
        if self.dispatch.strategy == "parallel" and not any(
            first not in self.tasks[second - 1].depends_on
            for first, second in zip(workers, workers[1:], strict=False)
        ):
            raise ValueError("没有可独立调度的工作")
        return self

    @cached_property
    def task_order(self) -> tuple[int, ...]:
        """每完成一项立即纳入刚解锁的任务。同优先级按原编号排序。"""
        graph: TopologicalSorter[int] = TopologicalSorter()
        for number, task in enumerate(self.tasks, 1):
            parents = task.depends_on
            if len(set(parents)) != len(parents) or any(
                parent < 1 or parent > len(self.tasks) or parent == number for parent in parents
            ):
                raise ValueError("前置任务重复、不存在或指向自身")
            graph.add(number, *parents)
        try:
            graph.prepare()
        except CycleError as error:
            raise ValueError("存在循环依赖") from error
        ready: list[tuple[str, int]] = []
        order = []
        while graph.is_active():
            for number in graph.get_ready():
                heappush(ready, (self.tasks[number - 1].priority, number))
            _, number = heappop(ready)
            order.append(number)
            graph.done(number)
        return tuple(order)


class CodeDefect(BaseModel):
    """只能引用原开发项，不能指定角色、命令或权限。"""

    model_config = ConfigDict(**_CONFIG, str_min_length=1, json_schema_extra=require_output_fields)
    task_id: int = Field(ge=1, le=MAX_TASKS)
    problem: Evidence
    evidence: Evidence
    case_ids: _CaseIds = Field(default_factory=tuple, exclude_if=lambda value: not value)
    locations: tuple[CodeLocation, ...] = Field(
        default_factory=tuple, max_length=3, exclude_if=lambda value: not value
    )


class ReviewReport(BaseModel):
    """缺陷须有证据，失败或受阻不触发修复。"""

    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        str_strip_whitespace=True,
        frozen=True,
        hide_input_in_errors=True,
    )
    status: Literal["completed", "blocked", "failed", "defects"]
    message: Evidence = Field(min_length=1)
    defects: tuple[CodeDefect, ...] = Field(max_length=32)

    @model_validator(mode="after")
    def validate_defects(self) -> Self:
        if (self.status == "defects") != bool(self.defects):
            raise ValueError("缺陷结论须与缺陷清单一致")
        return self

    def repair_ids(self, plan: TaskBreakdown) -> tuple[int, ...]:
        targets = {defect.task_id for defect in self.defects}
        if not targets.issubset(plan.developer_ids):
            raise ValueError("缺陷只能指向已授权的开发任务")
        if any(
            not set(defect.case_ids).issubset(plan.tasks[defect.task_id - 1].case_ids)
            for defect in self.defects
        ):
            raise ValueError("缺陷只能关联对应开发任务的验收案例")
        return tuple(number for number in plan.developer_ids if number in targets)


class IndependentTestReport(ReviewReport):
    """须明确报告通过，未运行或未知不得放行。"""

    passed: bool
    reuse_review: ReuseReview | None

    @model_validator(mode="after")
    def validate_result(self) -> Self:
        if self.passed != (self.status == "completed"):
            raise ValueError("通过标志与独立测试结论不一致")
        if self.status in ("completed", "defects") and self.reuse_review is None:
            raise ValueError("缺少测试入口和验证证据")
        return self
