"""单次请求内绑定角色、核对执行权限，并把调用计量和回执写入同一版本。"""

import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage

from workbench.agents import Role
from workbench.agents.role_agents import RoleAgent, RolePhase, get_agent, invoke_role
from workbench.capture.reads import capture_reads
from workbench.context.project_context import ProjectContext
from workbench.knowledge.runtime import track_role
from workbench.knowledge.trial import record_adoption, track_development
from workbench.logger import AgentCallId, agent_call_context, is_request_tracked, log_event
from workbench.logger.event_labels import RECEIPT_ISSUES
from workbench.models.role_thread import NativeRoleThread
from workbench.tools.continuation import read_session
from workbench.tools.execution_evidence import VerificationEvidence, collect_evidence
from workbench.tools.tool_cache import (
    read_counts,
    read_quality,
    read_recovery,
    read_stats,
    tool_timings,
)

from .dispatch import DispatchRun, RoleThreadReceipt
from .execution_report import ExecutionReport, StandaloneTestReport
from .intent_recognition import IntentDecision
from .output_schema import parse_role_output
from .role_inputs import prepare_input
from .task_state import (
    ReceiptTrackingError,
    Report,
    Step,
    TaskRecorder,
    TaskState,
    check_verification,
    covers_frontend,
)
from .work_plan import DEVELOPERS, IndependentTestReport, ReviewReport, TaskBreakdown


def read_report(
    reply: str,
    role: Role,
    step: Step = "task",
    plan: TaskBreakdown | None = None,
    proof: VerificationEvidence | None = None,
) -> Report | None:
    """只有独立测试和只读审查接受结构化缺陷，普通失败一律停止。"""
    report: Report
    issue = "schema"
    try:
        if step in ("test", "review"):
            if plan is None:
                issue = "assignment"
                raise ValueError("验证缺少原计划")
            schema = IndependentTestReport if step == "test" else ReviewReport
            report = parse_role_output(schema, reply)
            issue = "assignment"
            report.repair_ids(plan)
        else:
            contract = (
                StandaloneTestReport
                if role is Role.TEST_ENGINEER and step == "task"
                else ExecutionReport
            )
            report = parse_role_output(contract, reply)
            if role in DEVELOPERS:
                issue = "development"
                report.check_development(is_repair=step == "repair")
        if proof is not None:
            issue = "proof"
            check_verification(proof, role, plan, report)
    except ValueError:
        log_event(
            "agent.review.invalid" if step == "review" else "execution.invalid",
            "角色回执或缺陷归属无效",
            role=role,
            receipt_issue=RECEIPT_ISSUES[issue],
            level=logging.ERROR,
            exc_info=True,
        )
        return None
    if report.status == "defects":
        log_event("agent.defects", "已确认代码缺陷", role=role, level=logging.WARNING)
    elif step == "review" and report.status != "completed":
        log_event(
            "agent.review.blocked" if report.status == "blocked" else "agent.review.failed",
            "只读审查未完成",
            role=role,
            level=logging.WARNING if report.status == "blocked" else logging.ERROR,
        )
    else:
        log_event(
            "execution.report",
            "角色执行回执",
            role=role,
            status=report.status,
            level={"completed": logging.INFO, "blocked": logging.WARNING, "failed": logging.ERROR}[
                report.status
            ],
        )
    return report


@dataclass(kw_only=True, repr=False)
class RoleDispatch:
    """每个请求独占。调用前先占用版本，返回后只随本步结果推进。"""

    decision: IntentDecision
    roles: tuple[Role, ...]
    request_id: str
    models: Mapping[Role, BaseChatModel]
    text: str
    history: Sequence[HumanMessage | AIMessage]
    context: ProjectContext | None
    recorder: TaskRecorder | None
    prepare_only: bool
    planning_execution_authorized: bool = False
    verify_frontend: bool = False
    managed_preflight: bool = False
    state: TaskState = field(init=False)
    optional: frozenset[Role] = field(init=False)
    has_started_execution: bool = field(init=False)
    _agents: dict[Role, RoleAgent] = field(init=False, default_factory=dict)
    _pending: DispatchRun | None = field(init=False, default=None)

    @property
    def proof(self) -> VerificationEvidence | None:
        return self._pending.proof if self._pending else None

    def __post_init__(self) -> None:
        decision = self.decision if self.decision.intent == "execution" else None
        self.optional = self.decision.optional_developers
        self.state = (
            self.recorder.state if self.recorder else TaskState(decision=decision, dispatch_runs=())
        )
        self.has_started_execution = bool(self.state.reports)

    def bind(self, roles: Iterable[Role]) -> None:
        """首次执行前一次核对全部选中角色，避免半途才发现模型绑定冲突。"""
        for role in roles:
            if role not in self._agents:
                self._agents[role] = get_agent(role, self.models[role])

    def save(self, **changes: object) -> None:
        """正常、无效和中断回执共用一个落盘点。无记录器时也推进同一个任务状态。"""
        if self._pending is not None:
            run = self._pending
            if changes.get("status") in ("unconfirmed", "cancelled", "cancel_requested"):
                run = run.model_copy(update={"role_thread": None})
            changes["dispatch_runs"] = (*self.state.dispatch_runs, run)
        if self.recorder:
            self.recorder.save(**changes)
            self.state = self.recorder.state
        else:
            self.state = TaskState.model_validate({**dict(self.state), **changes})
        self._pending = None

    def invoke(
        self,
        role: Role,
        phase: RolePhase | None = None,
    ) -> str:
        with agent_call_context(self.request_id, role) as call_id:
            reply = self._invoke(role, phase, call_id)
            if phase is None and not reply.strip():
                log_event("agent.empty", "角色未返回有效文本", level=logging.ERROR, role=role)
            return reply

    def invoke_report(self, role: Role, step: Step | None = None) -> Report | None:
        """执行调用与回执校验处于同一范围。无计划时沿用单独执行契约。"""
        with agent_call_context(self.request_id, role) as call_id:
            with (
                track_role(self.request_id, call_id) as usage,
                track_development(
                    self.request_id,
                    call_id,
                    role,
                    step
                    if self.decision.intent == "execution"
                    and not self.prepare_only
                    and role in self.roles
                    else None,
                ),
            ):
                reply = self._invoke(role, step, call_id)
                report = read_report(reply, role, step or "task", self.state.breakdown, self.proof)
                usage.completed = bool(report and report.status == "completed")
                if usage.completed and isinstance(report, ExecutionReport) and role in DEVELOPERS:
                    message = record_adoption(report.message)
                    if message != report.message:
                        report = report.model_copy(update={"message": message})
                return report

    def _open_role_thread(self, role: Role, phase: RolePhase | None) -> NativeRoleThread | None:
        from workbench.models.codex_workspace import in_evaluation

        if self.recorder is None or phase is None or in_evaluation():
            return None
        planning = phase in ("document", "breakdown")
        if planning:
            runs = self.state.dispatch_runs if self.state.document is not None else ()
        else:
            runs = self.state.receipt_runs()
        plan = self.state.breakdown
        register_frontend = (
            self.verify_frontend
            and role in (Role.FRONTEND_DEVELOPER, Role.TEST_ENGINEER)
            and plan is not None
            and any(
                item.role is role and covers_frontend(plan, number)
                for number, item in enumerate(plan.tasks, 1)
            )
        )
        for run in reversed(runs):
            if run.role is role and (run.phase in ("document", "breakdown")) == planning:
                if receipt := run.role_thread:
                    return NativeRoleThread(
                        resume_thread_id=receipt.thread_id,
                        resume_authority=receipt.authority,
                        resume_usage=receipt.usage,
                        register_frontend_check=(
                            register_frontend or receipt.register_frontend_check
                        ),
                    )
                break
        return NativeRoleThread(register_frontend_check=register_frontend)

    def _invoke(self, role: Role, phase: RolePhase | None, call_id: AgentCallId) -> str:
        material = prepare_input(self.state, role, phase, self.roles, self.optional)
        execution = self.decision.intent == "execution"
        is_planning = role is Role.PROJECT_MANAGER and phase in ("document", "breakdown")
        if execution and not is_request_tracked(self.request_id):
            log_event("request.tracking.failed", "调用前监测中断", level=logging.ERROR)
            raise RuntimeError("无法核对执行监测")
        can_execute = (
            execution
            and not self.prepare_only
            and role in self.roles
            and phase in (None, "task", "test", "repair")
        )
        number = self.state.task_id
        plan = self.state.breakdown
        # prepare_input 已核对 ready、当前任务及其角色阶段，额外限制到有前端覆盖的项。
        can_verify_frontend = (
            self.verify_frontend is True and can_execute and covers_frontend(plan, number)
        )
        effort = prior = None
        if plan:
            repairs = 0
            if phase == "repair":
                repairs = sum(number in b.finding.repair_ids(plan) for b in self.state.batches)
                prior = next(
                    (r.effort for r in reversed(self.state.dispatch_runs) if r.task_id == number),
                    None,
                )
            effort = plan.dispatch.requested_effort(number, repairs)

        if self.recorder:
            self.recorder.save(status="unconfirmed")
        self.has_started_execution |= can_execute
        metrics: dict[str, object] = {}
        before = read_counts() if phase else None
        stats_before = read_stats() if phase else None
        quality_before = read_quality() if phase else None
        recovery_before = read_recovery() if phase else None
        timings_before = tool_timings() if phase else None
        development: tuple[VerificationEvidence, ...] = ()
        if plan and execution and not self.prepare_only and phase in ("test", "review"):
            development = tuple(
                proof
                for task_id in plan.developer_ids
                if (proof := self.state.development_evidence(task_id)) is not None
            )
        interrupted = None
        native_thread = self._open_role_thread(role, phase)
        try:
            with (
                collect_evidence(
                    role,
                    development=development,
                    frontend=can_verify_frontend,
                    preflight=(
                        can_execute
                        and phase == "task"
                        and number is not None
                        and self.state.requires_preflight(number)
                    ),
                ) as stage,
                read_session() as reads,
                capture_reads(phase, number, self.state.repair_rounds),
            ):
                reply = invoke_role(
                    self._agents[role],
                    text=self.text,
                    history=self.history,
                    material=material,
                    context=self.context,
                    request_id=self.request_id,
                    phase=phase,
                    execution_role=role if can_execute else None,
                    planning_execution_authorized=(
                        self.planning_execution_authorized and is_planning
                    ),
                    planning_development=is_planning and not DEVELOPERS.isdisjoint(self.roles),
                    effort=effort,
                    metrics=metrics,
                    **({"native_thread": native_thread} if native_thread else {}),
                    case_ids=self.state.document.case_ids
                    if phase == "breakdown" and self.state.document
                    else (),
                )
        except ReceiptTrackingError as error:
            # 只有已返回的答复可计量。追溯失败时仍核实回执，但绝不推进任务。
            interrupted = error
            reply = error.reply
        if phase:
            stats_after = read_stats()
            quality_after = read_quality()
            recovery_after = read_recovery()
            timings_after = tool_timings()
            self._pending = DispatchRun.from_metrics(
                role,
                phase,
                number,
                metrics,
                before,
                read_counts(),
                prior,
                stage.snapshot() if plan else None,
                agent_call_id=call_id,
                read_stats=stats_after.delta(stats_before) if stats_after is not None else None,
                read_quality=quality_after.delta(quality_before)
                if quality_after is not None
                else None,
                read_recovery=recovery_after.delta(recovery_before)
                if recovery_after is not None
                else None,
                read_followup=reads.followup_counts() if recovery_after is not None else None,
                tool_timings=timings_after.delta(timings_before)
                if timings_after is not None
                else None,
                role_thread=RoleThreadReceipt(
                    thread_id=native_thread.confirmed_thread_id,
                    authority=native_thread.confirmed_authority,
                    usage=native_thread.confirmed_usage,
                    register_frontend_check=native_thread.register_frontend_check,
                )
                if native_thread
                and native_thread.confirmed_thread_id
                and native_thread.confirmed_authority
                and interrupted is None
                else None,
            )
        if interrupted:
            if self.recorder and phase in ("task", "test", "repair", "review"):
                receipt = read_report(reply, role, phase, plan, self.proof)
                self.save(
                    status="unconfirmed",
                    stop_reason="monitor_interrupted" if receipt else "invalid_receipt",
                    interrupted_report=receipt,
                )
            raise interrupted
        return reply
