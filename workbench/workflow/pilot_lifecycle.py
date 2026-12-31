"""可信桌面宿主按原提交推进 Codex 直连研发。图只传路由，执行凭据不序列化。"""

from dataclasses import dataclass, replace
from typing import Literal, TypedDict

from langgraph.graph import END, START, StateGraph

from workbench.agents.pilot import PilotDecision
from workbench.agents.pilot_investigation import PilotInvestigation

from . import entry, pilot_developer
from .pilot_checkpoint import route_handoff
from .pilot_codex import (
    ManualRepairApproval,
    return_codex_candidate,
    submit_codex_candidate,
)
from .pilot_coverage import return_coverage_candidate
from .pilot_developer import PilotDeveloperRun, PilotDevelopmentHandoff
from .pilot_quality_bridge import WorkflowChecks, _WorkflowStart, run_native_workflow
from .pilot_review import PilotReviewRun, ReviewRequest, _AuditItem
from .pilot_state import PilotState, _read_snapshot, read_pilot_state, read_recorded_stage
from .pilot_submissions import (
    _find_submission,
    _has_submissions,
    get_pilot_owner,
    require_pilot_host,
    validate_submission_id,
)
from .pilot_test_checks import PilotApprovedCheck, _validate_checks
from .pilot_tester import PilotTestRetry
from .pilot_workflow import PilotWorkflowResult
from .task_store import TaskConflictError


@dataclass(frozen=True, slots=True)
class PlanRequest:
    text: str


@dataclass(frozen=True, slots=True)
class ManagerReturn:
    text: str
    dispatch: PilotDecision
    report: str | None
    manager_outcome: Literal["failed", "interrupted"] | None = None


@dataclass(frozen=True, slots=True)
class Development:
    decision: PilotDecision
    manager_report: str
    handoff: PilotDevelopmentHandoff


@dataclass(frozen=True, slots=True)
class Submit:
    development: Development
    execution_stopped: bool
    previous: PilotDeveloperRun | None = None
    checks: tuple[PilotApprovedCheck, ...] = ()
    review_scope: str = ""
    investigation: PilotInvestigation | None = None


@dataclass(frozen=True, slots=True)
class Verify:
    run: PilotDeveloperRun
    checks: tuple[PilotApprovedCheck, ...]
    review_scope: str
    test_retry: PilotTestRetry | None = None
    review_retry: ReviewRequest | None = None


@dataclass(frozen=True, slots=True)
class ReviseTests:
    run: PilotDeveloperRun
    review: PilotReviewRun
    reference: str
    execution_stopped: bool


@dataclass(frozen=True, slots=True)
class Repair:
    run: PilotDeveloperRun
    execution_stopped: bool
    manual: ManualRepairApproval | None = None


@dataclass(frozen=True, slots=True)
class Deliver:
    run: PilotDeveloperRun
    commit_id: str
    execution_stopped: bool


type PilotEvent = (
    PlanRequest | ManagerReturn | Development | Submit | Verify | ReviseTests | Repair | Deliver
)


class PilotHandoffError(TaskConflictError):
    """原宿主已签收决定，但未确认交接。决定只交还调用方，不写入异常文本。"""

    def __init__(self, decision: PilotDecision) -> None:
        super().__init__("决定已签收，交接未确认。请保存原决定并按原号核实，禁止重发")
        self.decision = decision


@dataclass(frozen=True, slots=True)
class LifecycleResult:
    """仅首次调用返回派发决定。阶段、失败来源与交付凭据从原任务读取。"""

    task_id: str
    phase: str
    run: PilotDeveloperRun | None = None
    state: PilotState | None = None
    commit_id: str | None = None
    decision: PilotDecision | None = None
    verification: PilotWorkflowResult | None = None
    preflight_failures: tuple[str, ...] = ()

    @property
    def failed_checks(self) -> tuple[str, ...]:
        test = self.state.test if self.state else None
        return (
            tuple(item.check_id for item in (test.results or ()) if item.outcome == "failed")
            if test and test.state in ("failed", "blocked")
            else self.preflight_failures
        )

    @property
    def defects(self) -> tuple[_AuditItem, ...]:
        review = self.state.review if self.state else None
        return review.defect.items if review and review.state == "defects" and review.defect else ()


def _restore(task_id: str, submission_id: str) -> LifecycleResult:
    owner = get_pilot_owner()
    with _read_snapshot() as db:
        if not _has_submissions(db):
            raise TaskConflictError("缺少原任务登记")
        submission = _find_submission(db, owner, submission_id)
        if submission is None or submission.task_id != task_id:
            raise TaskConflictError("须提供原宿主同号的提交及任务")
        saved = read_recorded_stage(db, task_id, submission.planning_status, direct_only=True)
        return LifecycleResult(
            task_id,
            saved.phase,
            saved.run,
            saved.state,
            saved.commit_id,
            preflight_failures=saved.state.preflight_failures if saved.state else (),
        )


def _handoff(
    current: LifecycleResult,
    submission_id: str,
    action: str | None = None,
    *,
    resume_id: str | None = None,
) -> str | None:
    state = current.state
    test = state.test if state else None
    review = state.review if state else None
    evidence = (
        current.run.call_id if current.run else None,
        state.candidate_tree if state else None,
        (test.run.call_id, test.state) if test else None,
        (review.run.call_id, review.state) if review else None,
        (
            state.repair_round,
            state.reason,
            state.recovery,
            state.check_manifest,
            state.budget_digest,
        )
        if state
        else None,
    )
    phase = current.phase
    if phase == "repair" and state and state.recovery == "manual_approval":
        if action == "repair":
            with pilot_developer.launch_check(current.task_id, "permission"):
                raise TaskConflictError("已达到同号返修上限，须核实本次人工授权")
        phase = "manual_approval"
    return route_handoff(
        current.task_id, submission_id, phase, evidence, action, resume_id=resume_id
    )


def _action(current: LifecycleResult, event: PilotEvent) -> str:
    if isinstance(event, (Verify, ReviseTests, Repair, Deliver)) and event.run != current.run:
        raise TaskConflictError("事件与当前候选调用不一致")
    if isinstance(event, ManagerReturn):
        if event.dispatch.task_id != current.task_id:
            raise TaskConflictError("原生经理回执与任务不符")
        return "review_plan"
    if isinstance(event, Development):
        if event.decision.task_id != current.task_id:
            raise TaskConflictError("规划与开发任务不符")
        return "develop"
    if isinstance(event, Submit):
        if event.development.decision.task_id != current.task_id or event.previous != current.run:
            raise TaskConflictError("送验须衔接原任务和上一轮调用")
        return "submit"
    if isinstance(event, Verify):
        return "verify"
    if isinstance(event, ReviseTests):
        return "revise_tests"
    if isinstance(event, Repair):
        return "approve_repair" if event.manual is not None else "repair"
    if isinstance(event, Deliver):
        return "deliver"
    raise TaskConflictError("当前阶段不允许该事件，请回查原任务")


class _Route(TypedDict):
    node: str


def run_pilot_lifecycle(
    *,
    task_id: str,
    submission_id: str,
    event: PilotEvent | None = None,
    authorized: bool = False,
    tester_available: bool = False,
) -> LifecycleResult:
    """一次明确授权只跨越一个宿主交接点。无事件只查原号，不启动或恢复角色。"""
    require_pilot_host()
    validate_submission_id(submission_id)
    if event is not None and authorized is not True:
        raise PermissionError("须核实本次研发阶段授权")
    decision: PilotDecision | None = None
    verification: PilotWorkflowResult | None = None
    check = event if isinstance(event, Verify) else None
    expected = event.run if isinstance(event, (Verify, ReviseTests, Repair, Deliver)) else None

    before: PilotState | None = None

    def require_tester() -> Literal[True]:
        if tester_available is not True:
            raise PermissionError("验收须由宿主确认测试角色可用")
        return tester_available

    if event is None:
        return _restore(task_id, submission_id)
    boundary = None
    if isinstance(event, PlanRequest):
        node = "plan"
    else:
        boundary = _restore(task_id, submission_id)
        before = boundary.state
        action = _action(boundary, event)
        interrupt_id = _handoff(boundary, submission_id, action)
        if not interrupt_id or boundary != _restore(task_id, submission_id):
            raise TaskConflictError("交接期间调用已变化，请回查原任务")
        node = "repair" if action == "approve_repair" else action

    def plan(state: _Route) -> _Route:
        nonlocal decision, task_id
        assert isinstance(event, PlanRequest)
        first = entry.begin_pilot_planning(event.text, task_id=task_id, submission_id=submission_id)
        if isinstance(first, PilotDecision):
            decision = first
        else:
            task_id = first.task_id
        return {"node": END}

    def review_plan(state: _Route) -> _Route:
        nonlocal decision
        assert isinstance(event, ManagerReturn)
        decision = entry.review_pilot_manager(
            event.text,
            dispatch=event.dispatch,
            report=event.report,
            manager_outcome=event.manager_outcome,
        )
        return {"node": END}

    def develop(state: _Route) -> _Route:
        assert isinstance(event, Development)
        entry.record_pilot_codex_stage(
            decision=event.decision,
            status="started",
            authorized=authorized,
            manager_report=event.manager_report,
            handoff=event.handoff,
        )
        return {"node": END}

    def submit(state: _Route) -> _Route:
        assert isinstance(event, Submit)
        nonlocal check, expected
        approved = event.development
        if event.checks or event.review_scope:
            plan = WorkflowChecks(checks=event.checks, review_scope=event.review_scope)
            _validate_checks(
                pilot_developer._ROOT, tuple(c.check_id for c in plan.checks), plan.checks
            )
            require_tester()
        run = submit_codex_candidate(
            decision=approved.decision,
            manager_report=approved.manager_report,
            handoff=approved.handoff,
            authorized=authorized,
            execution_stopped=event.execution_stopped,
            expected_call_id=event.previous.call_id if event.previous else None,
            investigation=event.investigation,
        )
        expected = run
        if event.checks:
            check = Verify(run, event.checks, event.review_scope)
            return {"node": "verify"}
        return {"node": END}

    def verify(state: _Route) -> _Route:
        nonlocal verification
        assert check is not None
        request = _WorkflowStart(
            developer_run=check.run,
            checks=check.checks,
            review_scope=check.review_scope,
            authorized=True,
            tester_available=require_tester(),
            developer_available=False,
            test_retry=check.test_retry,
            review_retry=check.review_retry,
        )
        verification = run_native_workflow(request, lambda _: None)
        return {"node": END}

    def revise_tests(state: _Route) -> _Route:
        assert isinstance(event, ReviseTests)
        return_coverage_candidate(
            event.run,
            event.review,
            event.reference,
            authorized=authorized,
            execution_stopped=event.execution_stopped,
        )
        return {"node": END}

    def repair(state: _Route) -> _Route:
        assert isinstance(event, Repair)
        return_codex_candidate(
            run=event.run,
            authorized=authorized,
            execution_stopped=event.execution_stopped,
            manual=event.manual,
        )
        return {"node": END}

    def deliver(state: _Route) -> _Route:
        assert isinstance(event, Deliver)
        evidence = read_pilot_state(event.run)
        entry.record_pilot_developer_stage(
            run=event.run,
            status="completed",
            execution_stopped=event.execution_stopped,
            independent_tests_passed=evidence.test is not None and evidence.test.state == "passed",
            review_passed=evidence.review is not None and evidence.review.state == "passed",
            commit_id=event.commit_id,
        )
        return {"node": END}

    # 有副作用的宿主操作与可重放的等待节点隔离。联合送验只在本次进程显式获批时验收。
    graph = StateGraph(_Route)
    nodes = (plan, review_plan, develop, submit, verify, revise_tests, repair, deliver)
    for step in nodes:
        graph.add_node(step.__name__, step)
        if step is not submit:
            graph.add_edge(step.__name__, END)
    graph.add_conditional_edges("submit", lambda route: route["node"], ["verify", END])
    graph.add_conditional_edges(START, lambda route: route["node"], [s.__name__ for s in nodes])
    try:
        graph.compile(checkpointer=False).invoke({"node": node})
        current = _restore(task_id, submission_id)
        if expected is not None and current.run != expected:
            raise TaskConflictError("验收期间调用已变化，请回查原任务")
        if verification is not None:
            latest = current.state
            quality = verification.quality
            previous = before if before and before.developer_run == current.run else None
            prior_test = previous.test if previous else None
            prior_review = previous.review if previous else None
            test = latest.test if latest else None
            review = latest.review if latest else None
            snapshot = verification.direct_state
            if snapshot is None and quality.status == "preflight_blocked":
                # 缺少验收映射时没有执行预检，只能沿用请求前状态或刚送验的空白状态。
                snapshot = previous
                if (
                    previous is None
                    and latest
                    and latest.phase == "preflight"
                    and not latest.recovery
                ):
                    snapshot = latest
            if (
                current.run != quality.developer_run
                or latest is None
                # 直连验收从不自行接回。签收后即使第一次读快照时已被接回，也属于下一次事件。
                or latest.reason in ("codex_returned", "coverage_returned")
                or latest != snapshot
                or (quality.test_run is None and (test != prior_test or review != prior_review))
                or (quality.test_run is not None and (not test or test.run != quality.test_run))
                # 明确重放可以回查原轮，外层阶段仍须对应未变化的最新签收。
                or (
                    verification.review is not None
                    and review != verification.review
                    and not (verification.is_retry_replay and latest == previous)
                )
                or (verification.review is None and review != prior_review)
                or (
                    quality.status == "unknown"
                    and test
                    and test.state not in ("claimed", "started")
                )
            ):
                raise TaskConflictError("验收期间调用已变化，请回查原任务")
        # 各入口在原事务内校验完整回执、停写与本轮授权。拒绝或原地回查均保留同一等待点。
        if boundary is not None and current != boundary:
            _handoff(boundary, submission_id, action, resume_id=interrupt_id)
        _handoff(current, submission_id)
        return replace(current, decision=decision, verification=verification)
    except Exception as error:
        # 任务库只保存摘要。签收后即便复读或检查点失败，也不能丢失唯一一次返回。
        if decision is not None:
            raise PilotHandoffError(decision) from error
        raise
