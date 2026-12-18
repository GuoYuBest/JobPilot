"""需求先定稿再拆分。文档和计划均为只读材料，不能授予执行权限。"""

from functools import cached_property
from graphlib import CycleError, TopologicalSorter
from heapq import heappop, heappush
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic.json_schema import SkipJsonSchema

from workbench.agents import Role
from workbench.logger.workflow_progress import MAX_TASKS

from .dispatch import DispatchPlan
from .execution_report import Evidence, ReuseReview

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

    @model_validator(mode="after")
    def validate_evidence(self) -> Self:
        if self.verdict != "ready":
            if not self.questions:
                raise ValueError("请列出待澄清或阻塞事项")
            return self
        evidence = self.model_dump(exclude={"verdict", "questions"})
        if self.questions or any(
            value.casefold() in {"", "-", "n/a", "todo", "null", "待补充", "未核对", "未知"}
            for value in evidence.values()
        ):
            raise ValueError("待澄清或缺少验证依据，不能拆分")
        return self


class AcceptanceCase(BaseModel):
    """需求中的可观察行为，不包含执行指令或权限。"""

    model_config = ConfigDict(**_CONFIG, str_min_length=1)
    kind: Literal["normal", "boundary", "failure"]
    when: Evidence
    expected: Evidence


_CASE_LABELS = {"normal": "正常", "boundary": "边界", "failure": "失败"}


Priority = Literal["P0", "P1", "P2"]


class SingleDelivery(BaseModel):
    """单一交付物的建议，不决定授权或执行角色。"""

    model_config = ConfigDict(**_CONFIG, json_schema_serialization_defaults_required=True)
    dispatch: DispatchPlan | SkipJsonSchema[None] = Field(default_factory=lambda: None)
    role: Literal[Role.FRONTEND_DEVELOPER, Role.BACKEND_DEVELOPER]
    priority: Priority


class RequirementAnalysis(_RequirementFields[tuple[AcceptanceCase, ...]]):
    """只校验新生成的分析，不用新规则重新解释已保存的需求。"""

    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    single_delivery: SingleDelivery | None = Field(default_factory=lambda: None)

    @model_validator(mode="after")
    def validate_cases(self) -> Self:
        if self.verdict == "ready":
            kinds = {case.kind for case in self.acceptance}
            if "normal" not in kinds or not kinds.intersection({"boundary", "failure"}):
                raise ValueError("需求须覆盖正常场景及至少一种边界或失败场景")
        if len({case.when for case in self.acceptance}) != len(self.acceptance):
            raise ValueError("相同条件须合并预期结果，存在冲突时先澄清")
        return self

    def to_document(self) -> RequirementDocument:
        """每个案例只保存一份。完整验收文本沿用原有长度和依据校验，禁止截断。"""
        fields = self.model_dump(exclude={"acceptance", "single_delivery"})
        fields["acceptance"] = "\n".join(
            f"{index}. [{_CASE_LABELS[case.kind]}] {case.when} → {case.expected}"
            for index, case in enumerate(self.acceptance, 1)
        )
        return RequirementDocument.model_validate(fields)


class WorkTask(BaseModel):
    """任务不能携带编号、执行权限、关联请求或完成状态。"""

    model_config = ConfigDict(**_CONFIG, str_min_length=1, serialize_by_alias=True)
    title: str
    role: Role
    priority: Priority
    depends_on: tuple[int, ...] = Field(alias="dependsOn")
    acceptance: str


class TaskBreakdown(BaseModel):
    """每个任务对应一次独立调用，限制单次建议的规模，拒绝重复分派。"""

    model_config = ConfigDict(**_CONFIG, json_schema_serialization_defaults_required=True)
    dispatch: DispatchPlan | SkipJsonSchema[None] = Field(default_factory=lambda: None)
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
                ),
                WorkTask(
                    title="独立验证全部验收条件并检查回归",
                    role=Role.TEST_ENGINEER,
                    priority=suggestion.priority,
                    dependsOn=(1,),
                    acceptance=document.acceptance,
                ),
            ),
        )
        return proposal if proposal.matches_roles(roles, optional) else None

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
        removable = optional & DEVELOPERS if self.dispatch and self.developer_ids else frozenset()
        return (
            set(roles) - removable <= chosen <= set(roles)
            and bool(self.test_ids)
            and self.task_order == self.developer_ids + self.test_ids
        )

    @model_validator(mode="after")
    def validate_tasks(self) -> Self:
        if len({(task.role, task.title.casefold()) for task in self.tasks}) != len(self.tasks):
            raise ValueError("同一角色的任务不能重名")
        if not self.task_order:
            raise ValueError("没有可调度的任务")
        if self.dispatch:
            if any(
                not set(self.developer_ids).issubset(self.tasks[test - 1].depends_on)
                for test in self.test_ids
            ):
                raise ValueError("独立测试必须依赖全部开发项")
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

    model_config = ConfigDict(**_CONFIG, str_min_length=1)
    task_id: int = Field(ge=1, le=MAX_TASKS)
    problem: Evidence
    evidence: Evidence


class ReviewReport(BaseModel):
    """只接受明确列出证据的缺陷。失败或受阻不能触发修复。"""

    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        str_strip_whitespace=True,
        frozen=True,
        hide_input_in_errors=True,
        json_schema_serialization_defaults_required=True,
    )
    status: Literal["completed", "blocked", "failed", "defects"]
    message: Evidence = Field(min_length=1)
    defects: tuple[CodeDefect, ...] = Field(default_factory=tuple, max_length=32)

    @model_validator(mode="after")
    def validate_defects(self) -> Self:
        if (self.status == "defects") != bool(self.defects):
            raise ValueError("缺陷结论须与缺陷清单一致")
        return self

    def repair_ids(self, plan: TaskBreakdown) -> tuple[int, ...]:
        targets = {defect.task_id for defect in self.defects}
        if not targets.issubset(plan.developer_ids):
            raise ValueError("缺陷只能指向已授权的开发任务")
        return tuple(number for number in plan.developer_ids if number in targets)


class IndependentTestReport(ReviewReport):
    """完成测试工作还需明确报告通过，未运行或结果未知不能放行。"""

    passed: bool
    reuse_review: ReuseReview | None

    @model_validator(mode="after")
    def validate_result(self) -> Self:
        if self.passed != (self.status == "completed"):
            raise ValueError("通过标志与独立测试结论不一致")
        if self.status in ("completed", "defects") and self.reuse_review is None:
            raise ValueError("缺少测试入口和验证证据")
        return self
