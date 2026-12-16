"""需求先定稿再拆分。文档和计划均为只读材料，不能授予执行权限。"""

from functools import cached_property
from graphlib import CycleError, TopologicalSorter
from heapq import heappop, heappush
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.logger.workflow_progress import MAX_TASKS
from core.roles import Role

_CONFIG = ConfigDict(
    frozen=True,
    extra="forbid",
    strict=True,
    hide_input_in_errors=True,
    str_strip_whitespace=True,
    str_max_length=1024,
)


class RequirementDocument(BaseModel):
    """冲突、问题与可行性须在拆分之前核对。"""

    model_config = _CONFIG
    verdict: Literal["ready", "clarify", "blocked"]
    goal: str
    scope: str
    acceptance: str
    questions: str
    reverse: str
    counterexample: str
    conflict: str
    feasibility: str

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


class WorkTask(BaseModel):
    """任务不能携带编号、执行权限、关联请求或完成状态。"""

    model_config = ConfigDict(**_CONFIG, str_min_length=1, serialize_by_alias=True)
    title: str
    role: Role
    priority: Literal["P0", "P1", "P2"]
    depends_on: tuple[int, ...] = Field(alias="dependsOn")
    acceptance: str


class TaskBreakdown(BaseModel):
    """每个任务对应一次独立调用，限制单次建议的规模，拒绝重复分派。"""

    model_config = _CONFIG
    tasks: tuple[WorkTask, ...] = Field(min_length=1, max_length=MAX_TASKS)

    @model_validator(mode="after")
    def validate_tasks(self) -> Self:
        if len({(task.role, task.title.casefold()) for task in self.tasks}) != len(self.tasks):
            raise ValueError("同一角色的任务不能重名")
        if not self.task_order:
            raise ValueError("没有可调度的任务")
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


class ReviewReport(BaseModel):
    """只读审查的结论只能阻止交付，不能授权修复或替代入口验收。"""

    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)
    status: Literal["completed", "blocked", "failed"]
    message: str = Field(min_length=1)
