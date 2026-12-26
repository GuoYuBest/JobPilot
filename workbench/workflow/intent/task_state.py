"""开发编排的恢复依据。状态不携带执行授权，也不从监测日志还原。"""

from collections.abc import Iterator
from typing import Literal, Protocol, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from workbench.agents import Role
from workbench.tools.execution_evidence import VerificationEvidence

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

type Step = Literal["task", "test", "repair", "review"]
type Report = ExecutionReport | ReviewReport


def covers_frontend(plan: TaskBreakdown | None, number: int | None) -> bool:
    """独测项都依赖全部开发项，实际覆盖范围只能看本项的验收编号。"""
    if plan is None or number is None or not 1 <= number <= len(plan.tasks):
        return False
    task = plan.tasks[number - 1]
    if task.role == Role.FRONTEND_DEVELOPER:
        return True
    return task.role == Role.TEST_ENGINEER and any(
        item.role == Role.FRONTEND_DEVELOPER and not set(item.case_ids).isdisjoint(task.case_ids)
        for item in plan.tasks
    )


def check_verification(
    proof: VerificationEvidence,
    role: Role,
    plan: TaskBreakdown | None,
    report: Report,
    *,
    persisted: bool = False,
) -> None:
    """仅用于提供标准工具的通道，不能将模型文字当作实际执行记录。"""
    if report.status not in ("completed", "defects"):
        return
    if not proof.is_confirmed:
        raise ValueError("执行证据签收未确认")
    if report.status == "completed" and proof.frontend_passed is False:
        raise ValueError("前端验证未通过或当前版本缺少有效证据")
    if role == Role.CODE_REVIEWER and (
        not proof.diff_read
        or not (proof.review_complete or (persisted and proof.review_complete is None))
    ):
        raise ValueError("审查未核对 Git 差异")
    tests_backend = (
        role == Role.TEST_ENGINEER
        and plan
        and any(task.role == Role.BACKEND_DEVELOPER for task in plan.tasks)
    )
    if report.status == "defects":
        if tests_backend and not (proof.has_verified or proof.has_test_failure):
            raise ValueError("独立测试缺陷缺少本次实际测试证据")
        return
    if (role == Role.BACKEND_DEVELOPER or tests_backend) and not proof.has_verified:
        raise ValueError("后端改动缺少本次角色最终版本的测试证据")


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
    "agent_error",
    "monitor_interrupted",
    "invalid_receipt",
    "unknown_result",
    "repair_limit",
    "preflight_unsupported",
    "preflight_unverified",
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


class WorkspaceBusyError(RuntimeError):
    """该工作区已有执行占用，本次未启动写入或验证。"""


class ModelInputError(RuntimeError):
    """发送前拒绝目标输入。只允许宿主提供可展示的固定说明，不含模型或异常原文。"""


class UnconfirmedResultError(RuntimeError):
    """角色可能已执行，但没有可核验的输出。"""


class InvalidMaterialSelectionError(UnconfirmedResultError):
    """本机选材取得答复，但答复未通过原文编号校验。"""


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


class PlanRework(BaseModel):
    """一次开工能力改派。历史计划和已验收前缀随原任务保存。"""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid", hide_input_in_errors=True)
    original: TaskBreakdown
    completed_ids: tuple[int, ...]
    unsupported_ids: tuple[int, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def check_original(self) -> Self:
        if self.original.developer_ids[: len(self.completed_ids)] != self.completed_ids or not (
            set(self.unsupported_ids) <= set(self.original.developer_ids[len(self.completed_ids) :])
        ):
            raise ValueError("计划返工须沿用已完成前缀及待开工开发项")
        return self

    def check_checkpoint(self, proposal: TaskBreakdown) -> None:
        if proposal.developer_ids[: len(self.completed_ids)] != self.completed_ids or any(
            proposal.tasks[number - 1] != self.original.tasks[number - 1]
            or proposal.dispatch.assignment(number) != self.original.dispatch.assignment(number)
            for number in self.completed_ids
        ):
            raise ValueError("计划返工不能修改已核实的任务及指派")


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
    plan_rework: PlanRework | None = None

    def next_assignment(self) -> tuple[Role, Step]:
        """只从当前回执前缀决定角色和阶段。"""
        plan = self.breakdown
        if not plan or self.status != "ready" or self.phase not in ("task", "review"):
            raise ValueError("计划尚未就绪或已经结束")
        number = self.task_id
        if number is None:
            return Role.CODE_REVIEWER, "review"
        role = plan.tasks[number - 1].role
        if self.pending_fixes:
            return role, "repair"
        if number in plan.test_ids and plan.developer_ids:
            return role, "test"
        return role, "task"

    def saved_reports(self) -> Iterator[tuple[int | None, Report]]:
        """重建入口所需的全部证据，不把历史答复重新发送给角色。"""
        plan = self.breakdown
        if not plan:
            return
        count = len(plan.developer_ids)
        yield from zip(plan.developer_ids, self.reports[:count], strict=False)
        for batch in self.batches:
            yield from zip(plan.test_ids, batch.passed_tests, strict=False)
            test_id = (
                plan.test_ids[len(batch.passed_tests)]
                if isinstance(batch.finding, IndependentTestReport)
                else None
            )
            yield test_id, batch.finding
            yield from zip(batch.finding.repair_ids(plan), batch.fixes, strict=False)
        yield from zip(plan.test_ids, self.reports[count:], strict=False)
        if self.review:
            yield None, self.review

    def development_evidence(self, number: int) -> VerificationEvidence | None:
        """只读最近一次对应开发或返修的结果，不能拿旧轮次填补未知。"""
        for run in reversed(self.dispatch_runs):
            if run.task_id == number and run.phase in ("task", "repair"):
                return run.proof
        return None

    def requires_preflight(self, number: int, *, plan: TaskBreakdown | None = None) -> bool:
        plan = plan or self.breakdown
        return bool(
            plan
            and self.document
            and number in plan.developer_ids
            and self.document.preflight_cases.intersection(plan.tasks[number - 1].case_ids)
        )

    def missing_preflight_ids(self, *, include_interrupted_prefix: bool = False) -> tuple[int, ...]:
        plan = self.breakdown
        if not plan or not self.document or not self.document.preflight_cases:
            return ()
        verified = {
            run.task_id
            for run in self.receipt_runs(include_interrupted_prefix=include_interrupted_prefix)
            if run.phase == "task" and run.proof and run.proof.preflight_verified
        }
        return tuple(
            i for i in plan.developer_ids if i not in verified and self.requires_preflight(i)
        )

    def changed_paths(self, number: int) -> tuple[str, ...]:
        proof = self.development_evidence(number)
        return proof.changed_paths if proof else ()

    def test_evidence(self) -> list[dict[str, object]]:
        """只给审查提供当前轮独立测试中宿主已签收的凭据。"""
        records: list[dict[str, object]] = []
        for run in reversed(self.dispatch_runs):
            if run.phase != "test":
                break
            proof = run.proof
            if proof is None or not proof.is_confirmed:
                continue
            record: dict[str, object] = {}
            if proof.has_verified:
                record.update(
                    verified_targets=proof.verified_targets,
                    tests_passed=proof.tests_passed,
                )
            if proof.frontend_passed is True:
                record["frontend_passed"] = True
            if record:
                records.append({"id": run.task_id, **record})
        return records[::-1]

    def _receipt_steps(
        self, plan: TaskBreakdown
    ) -> Iterator[tuple[int | None, Role, Step, Report]]:
        developed: set[int] = set()
        for number, report in self.saved_reports():
            role = plan.tasks[number - 1].role if number else Role.CODE_REVIEWER
            phase: Step
            if number is None:
                phase = "review"
            elif number in developed:
                phase = "repair"
            elif number in plan.test_ids and plan.developer_ids:
                phase = "test"
            else:
                phase = "task"
                developed.add(number)
            yield number, role, phase, report

    def receipt_runs(self, *, include_interrupted_prefix: bool = False) -> tuple[DispatchRun, ...]:
        """默认仅完整匹配时附调用编号。监测可读取中断前已保存的完整回执前缀。"""
        if not self.breakdown:
            return ()
        runs = tuple(
            run for run in self.dispatch_runs if run.phase not in ("document", "breakdown")
        )
        expected = tuple(
            (number, role, phase) for number, role, phase, _ in self._receipt_steps(self.breakdown)
        )
        if include_interrupted_prefix and self.status in (
            "unconfirmed",
            "cancel_requested",
            "cancelled",
        ):
            runs = runs[: len(expected)]
        return runs if tuple((run.task_id, run.role, run.phase) for run in runs) == expected else ()

    def _check_proofs(self, plan: TaskBreakdown) -> None:
        receipts = self._receipt_steps(plan)
        for run in self.dispatch_runs:
            if run.phase in ("document", "breakdown"):
                if run.proof:
                    raise ValueError("规划不能带执行证据")
                continue
            receipt = next(receipts, None)
            if receipt is None:
                # 未确认的调用允许留存现场，不得据此推进。
                if self.status not in ("unconfirmed", "cancel_requested", "cancelled"):
                    raise ValueError("执行证据缺少对应回执")
                continue
            number, role, phase, report = receipt
            if number != run.task_id or role != run.role or phase != run.phase:
                raise ValueError("执行证据与调度顺序不一致")
            if run.proof is not None:
                if run.proof.preflight_verified and (
                    phase != "task" or number is None or not self.requires_preflight(number)
                ):
                    raise ValueError("开工证据必须对应首次开发项")
                if run.proof.frontend_passed is not None and not covers_frontend(plan, number):
                    raise ValueError("前端验证证据与计划项不一致")
                check_verification(run.proof, role, plan, report, persisted=True)
        if next(receipts, None) is not None:
            raise ValueError("执行回执缺少调用记录")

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
        has_source = False
        call_ids: set[str] = set()
        for run in self.dispatch_runs:
            if run.agent_call_id is not None:
                if run.agent_call_id in call_ids:
                    raise ValueError("角色调用编号重复")
                call_ids.add(run.agent_call_id)
            # 旧快照可按前缀恢复。新版调用即使改走非标准通道也必须明确记录来源。
            if run.standard_tools is None and has_source:
                raise ValueError("调用记录缺少执行证据来源")
            has_source = run.standard_tools is not None
            if run.proof and not plan:
                raise ValueError("执行证据缺少对应计划")
            if run.phase in ("document", "breakdown", "review"):
                if run.task_id is not None:
                    raise ValueError("规划与审查调用不绑定子任务编号")
            elif not plan or run.task_id not in plan.task_order:
                raise ValueError("调用记录缺少有效的子任务编号")
        if plan:
            assert self.document is not None
            plan.check_coverage(self.document)
            if self.plan_rework:
                self.plan_rework.original.check_coverage(self.document)
                self.plan_rework.check_checkpoint(plan)
                prefix = self.reports[: len(self.plan_rework.completed_ids)]
                if len(prefix) != len(self.plan_rework.completed_ids) or any(
                    report.status != "completed" for report in prefix
                ):
                    raise ValueError("计划返工缺少原完成回执")
            if any(run.proof for run in self.dispatch_runs):
                self._check_proofs(plan)
            for number, report in zip(plan.task_order, self.reports, strict=False):
                if isinstance(report, ExecutionReport):
                    if number in plan.developer_ids:
                        report.check_development(is_repair=False)
                    elif plan.developer_ids:
                        raise ValueError("开发后的测试须提交独立测试回执")
                elif not plan.developer_ids or number not in plan.test_ids:
                    raise ValueError("独立测试回执与任务不符")
        elif self.plan_rework:
            raise ValueError("计划返工缺少原计划")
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
        if self.review is not None and self.missing_preflight_ids():
            raise ValueError("审查缺少首次开发的开工时序证据")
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

    @property
    def is_evaluation(self) -> bool: ...

    @property
    def has_execution_handoff(self) -> bool: ...

    def save(self, **changes: object) -> None: ...
