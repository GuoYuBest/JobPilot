"""开发工作台与项目经理交换的只读建议。任务编号取自数组位置，从 1 开始。"""

from graphlib import CycleError, TopologicalSorter
from heapq import heappop, heappush
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.roles import Role

_ANALYSIS_HEADER = "请项目经理只分析以下需求，保留限制与否定条件，不执行开发或测试。"
_CONFIG = ConfigDict(
    frozen=True, extra="forbid", strict=True, hide_input_in_errors=True, str_strip_whitespace=True
)


def is_plan_request(text: str) -> bool:
    """只识别工作台分析请求的首行。正文、历史和建议角色不能授予权限。"""
    first_line = text.lstrip().partition("\n")[0].strip()
    return first_line.removeprefix("JobPilot 讨论 ").lstrip() == _ANALYSIS_HEADER


class WorkTask(BaseModel):
    """建议任务不能携带编号、执行权限、关联请求或完成状态。"""

    model_config = ConfigDict(**_CONFIG, str_min_length=1)
    title: str
    role: Role
    priority: Literal["P0", "P1", "P2"]
    depends_on: tuple[int, ...] = Field(alias="dependsOn")
    acceptance: str


class WorkProposal(BaseModel):
    """建议及验证依据。待澄清时可留空未知内容，不生成任务。"""

    model_config = _CONFIG
    goal: str
    scope: str
    acceptance: str
    questions: str
    reverse: str
    counterexample: str
    conflict: str
    feasibility: str
    comparison: str
    ab: str
    tasks: tuple[WorkTask, ...]

    @model_validator(mode="after")
    def validate_proposal(self) -> Self:
        if self.questions:
            if self.tasks:
                raise ValueError("有待澄清问题时不能安排任务")
            return self
        if not all(
            (
                self.goal,
                self.scope,
                self.acceptance,
                self.reverse,
                self.counterexample,
                self.conflict,
                self.feasibility,
            )
        ):
            raise ValueError("需要补充需求和验证依据，或列出待澄清问题")
        self.get_task_order()
        return self

    def get_task_order(self) -> tuple[int, ...]:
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
