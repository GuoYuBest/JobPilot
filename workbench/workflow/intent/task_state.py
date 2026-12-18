"""开发编排的恢复依据。状态不携带执行授权，也不从监测日志还原。"""

from typing import Literal, Protocol, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from workbench.agents import Role

from .dispatch import DispatchRun
from .execution_report import ExecutionReport
from .intent_recognition import IntentDecision
from .work_plan import (
    MAX_REPAIR_ROUNDS,
    IndependentTestReport,
    RequirementDocument,
    ReviewReport,
    TaskBreakdown,
)

type TaskStatus = Literal[
    "ready",
    "waiting_confirmation",
    "unconfirmed",
    "blocked",
    "failed",
    "completed",
    "cancel_requested",
    "cancelled",
]
type TaskPhase = Literal["intent", "document", "breakdown", "task", "review", "delivery"]
type StopReason = Literal[
    "agent_error", "monitor_interrupted", "invalid_receipt", "unknown_result", "repair_limit"
]


class TaskPersistenceError(RuntimeError):
    """快照无法确认时停止本次调用，不再尝试更新状态。"""


class TaskCancelledError(TaskPersistenceError):
    """原任务已取消，不再启动后续步骤。"""


class ReceiptTrackingError(TaskPersistenceError):
    """已收到角色答复，但使用记录未确认。正文只供编排层按本步契约核验。"""

    def __init__(self, reply: str) -> None:
        super().__init__("角色回执已返回，摘要使用记录待核实。")
        self.reply = reply


class MonitoringInterruptedError(OSError):
    """执行通道中断，不能确认当前步骤或继续调用。"""


class ModelInputError(RuntimeError):
    """发送前拒绝目标输入。只允许宿主提供可展示的固定说明，不含模型或异常原文。"""


class UnconfirmedResultError(RuntimeError):
    """角色可能已执行，但没有可核验的输出。"""


class RepairBatch(BaseModel):
    """一次明确的缺陷结论及其修复回执。上限后的最后一批只保留证据。"""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid", hide_input_in_errors=True)
    passed_tests: tuple[IndependentTestReport, ...]
    finding: IndependentTestReport | ReviewReport
    fixes: tuple[ExecutionReport, ...]

    def pending_ids(self, plan: TaskBreakdown) -> tuple[int, ...]:
        targets = self.finding.repair_ids(plan)
        count = sum(report.status == "completed" for report in self.fixes)
        return targets[count:]

    def check_plan(self, plan: TaskBreakdown) -> None:
        is_test = isinstance(self.finding, IndependentTestReport)
        if (
            not plan.test_ids
            or len(self.passed_tests) > len(plan.test_ids)
            or is_test != (len(self.passed_tests) < len(plan.test_ids))
            or any(not test.passed for test in self.passed_tests)
            or self.finding.status != "defects"
            or len(self.fixes) > len(self.finding.repair_ids(plan))
            or any(report.status != "completed" for report in self.fixes[:-1])
        ):
            raise ValueError("缺陷来源、测试或修复回执与计划不一致")
        for fix in self.fixes:
            fix.check_development(is_repair=True)


class TaskState(BaseModel):
    """按实际调度顺序存放回执，暂停位置由已验证的前缀唯一确定。"""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid", hide_input_in_errors=True)
    status: TaskStatus = "ready"
    question: str | None = Field(default=None, min_length=1, max_length=4096)
    decision: IntentDecision | None = None
    document: RequirementDocument | None = None
    breakdown: TaskBreakdown | None = None
    dispatch_runs: tuple[DispatchRun, ...]
    reports: tuple[ExecutionReport | IndependentTestReport, ...] = ()
    review: ReviewReport | None = None
    repair_rounds: int = Field(default=0, ge=0, le=MAX_REPAIR_ROUNDS)
    batches: tuple[RepairBatch, ...] = Field(default=(), max_length=MAX_REPAIR_ROUNDS + 1)
    stop_reason: StopReason | None = None
    interrupted_report: ExecutionReport | IndependentTestReport | ReviewReport | None = None

    @property
    def pending_fixes(self) -> tuple[int, ...]:
        if self.breakdown and self.batches:
            return self.batches[-1].pending_ids(self.breakdown)
        return ()

    @property
    def needs_intervention(self) -> bool:
        return self.repair_rounds >= MAX_REPAIR_ROUNDS and bool(self.pending_fixes)

    def can_resume_plan(self, roles: tuple[Role, ...]) -> bool:
        """恢复时重新核对当前授权角色和人工介入条件。"""
        plan = self.breakdown
        if not plan:
            return True
        optional = self.decision.optional_developers if self.decision else frozenset()
        return plan.matches_roles(roles, optional) and not self.needs_intervention

    @property
    def completed_ids(self) -> tuple[int, ...]:
        if self.breakdown is None:
            return ()
        count = sum(report.status == "completed" for report in self.reports)
        pending = self.pending_fixes
        return tuple(i for i in self.breakdown.task_order[:count] if i not in pending)

    @property
    def task_id(self) -> int | None:
        if self.breakdown is None:
            return None
        if self.pending_fixes:
            return self.pending_fixes[0]
        order = self.breakdown.task_order
        index = len(self.completed_ids)
        return order[index] if index < len(order) else None

    @property
    def phase(self) -> TaskPhase:
        if self.decision is None:
            return "intent"
        if self.document is None or self.document.verdict != "ready":
            return "document"
        if self.breakdown is None:
            return "breakdown"
        if self.task_id is not None:
            return "task"
        if any(task.role != Role.TEST_ENGINEER for task in self.breakdown.tasks) and (
            self.review is None or self.review.status != "completed"
        ):
            return "review"
        return "delivery"

    @model_validator(mode="after")
    def validate_progress(self) -> Self:
        if (self.status == "waiting_confirmation") != (self.question is not None):
            raise ValueError("等待确认时须有问题")
        if self.decision is not None and (
            self.decision.intent != "execution" or self.decision.question
        ):
            raise ValueError("仅保存已明确的执行意图")
        if self.document is not None and self.decision is None:
            raise ValueError("需求文档缺少执行意图")
        if self.breakdown is not None and (
            self.document is None or self.document.verdict != "ready"
        ):
            raise ValueError("计划缺少有效文档")
        if self.reports and (
            self.breakdown is None
            or len(self.reports) > len(self.breakdown.tasks)
            or any(report.status != "completed" for report in self.reports[:-1])
        ):
            raise ValueError("任务回执与调度顺序不一致")
        plan = self.breakdown
        for run in self.dispatch_runs:
            if run.phase in ("document", "breakdown", "review"):
                if run.task_id is not None:
                    raise ValueError("规划与审查调用不绑定子任务编号")
            elif not plan or run.task_id not in plan.task_order:
                raise ValueError("调用记录缺少有效的子任务编号")
        if plan:
            for number, report in zip(plan.task_order, self.reports, strict=False):
                if isinstance(report, ExecutionReport):
                    if number in plan.developer_ids:
                        report.check_development(is_repair=False)
                    elif plan.developer_ids:
                        raise ValueError("开发后的测试须提交独立测试回执")
                elif not plan.developer_ids or number not in plan.test_ids:
                    raise ValueError("独立测试回执与任务不符")
        if self.batches:
            self._check_repairs()
        elif self.repair_rounds:
            raise ValueError("累计修复次数缺少批次记录")
        if self.stop_reason == "repair_limit" and not self.needs_intervention:
            raise ValueError("未达到人工介入条件")
        if self.interrupted_report is not None and (
            self.status not in ("unconfirmed", "cancel_requested")
            or self.stop_reason != "monitor_interrupted"
        ):
            raise ValueError("监测中断时的回执只供核实，不能推进流程")
        if self.status in ("ready", "completed") and self.stop_reason:
            raise ValueError("有停止原因时不得继续")
        if self.review is not None and (self.breakdown is None or self.task_id is not None):
            raise ValueError("任务未完成，不能审查")
        if (
            self.status == "waiting_confirmation"
            and not self.needs_intervention
            and self.phase not in ("intent", "document")
        ):
            if self.phase != "task" or self.reports:
                raise ValueError("只能在首次执行前确认计划")
        if self.status in ("ready", "waiting_confirmation", "completed") and (
            (self.document is not None and self.document.verdict == "blocked")
            or (self.reports and self.reports[-1].status != "completed")
            or (self.review is not None and self.review.status != "completed")
        ):
            raise ValueError("存在未通过的回执，不能继续")
        if self.status == "completed" and self.phase != "delivery":
            raise ValueError("步骤不完整，不能报告完成")
        return self

    def _check_repairs(self) -> None:
        plan = self.breakdown
        if not plan or len(self.reports) < len(plan.developer_ids):
            raise ValueError("开发尚未完成，禁止修复")
        for batch in self.batches:
            batch.check_plan(plan)
        if any(batch.pending_ids(plan) for batch in self.batches[:-1]):
            raise ValueError("前一批修复未完成")
        if len(self.batches) - bool(self.pending_fixes) != self.repair_rounds:
            raise ValueError("累计修复次数不符")
        if self.pending_fixes:
            if len(self.reports) != len(plan.developer_ids) or any(
                report.status != "completed" for report in self.reports
            ):
                raise ValueError("修复前须归档旧测试，不得复用旧结论")
            if self.status == "ready" and any(
                fix.status != "completed" for fix in self.batches[-1].fixes
            ):
                raise ValueError("修复未通过，不能继续")
        if self.needs_intervention and (
            self.status not in ("waiting_confirmation", "cancelled")
            or self.stop_reason != "repair_limit"
            or self.batches[-1].fixes
        ):
            raise ValueError("已达上限，禁止继续修复")


class TaskRecorder(Protocol):
    """由开发入口注入本次请求独占的记录器。保存失败必须终止分派。"""

    @property
    def request_id(self) -> str: ...

    @property
    def state(self) -> TaskState: ...

    def save(self, **changes: object) -> None: ...
