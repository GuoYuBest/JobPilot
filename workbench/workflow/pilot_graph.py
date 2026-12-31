"""Pilot 验收状态图。只编排本次宿主已批准的步骤，不持有角色权限。"""

from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import LiteralString, TypedDict

from langgraph.config import get_config
from langgraph.graph import END, START, StateGraph

from workbench.agents.pilot_tester import PilotTesterReport

from . import entry
from .intent.output_schema import parse_role_output
from .intent.task_state import UnconfirmedResultError
from .pilot_developer import PilotDeveloperRun
from .pilot_native_run import PilotNativeRunError
from .pilot_quality import (
    _UNCERTAIN,
    PilotQualityResult,
    PilotQualityStatus,
    _claiming,
    _Diagnose,
    _log_test_error,
    _Preflight,
    _prepare_quality_steps,
    _Repair,
    _Tester,
    _verify_tested_tree,
)
from .pilot_review import PilotReviewRetry
from .pilot_state import PilotState, read_pilot_state, save_preflight
from .pilot_test_checks import PilotApprovedCheck, open_pilot_test_checks, verify_pilot_check_plan
from .pilot_tester import (
    PilotTesterRun,
    PilotTesterSnapshot,
    PilotTestRetry,
    claim_pilot_test_retry,
    describe_test_block,
    resolve_test_state,
)
from .pilot_workflow import PilotWorkflowResult, _AuditRepair, _repair_review_defect
from .task_store import TaskConflictError, read_task_store


class _Flow(TypedDict):
    run: PilotDeveloperRun
    next_node: str


def run_quality_graph(
    *,
    developer_run: PilotDeveloperRun,
    checks: Sequence[PilotApprovedCheck],
    authorized: bool,
    tester_available: bool,
    developer_available: bool,
    run_tester: _Tester,
    run_repair: _Repair,
    diagnose_failure: _Diagnose,
    preflight_tester: _Preflight | None,
    sandbox_mailbox: bool,
    test_retry: PilotTestRetry | None,
    review: Callable[[PilotQualityResult], PilotWorkflowResult] | None = None,
    audit_repair: _AuditRepair | None = None,
    review_retry: PilotReviewRetry | None = None,
) -> PilotWorkflowResult:
    """在图内核实原宿主的授权，图状态不接收执行回调和外部快照。"""
    steps = _prepare_quality_steps(
        developer_run=developer_run,
        checks=checks,
        authorized=authorized,
        tester_available=tester_available,
        developer_available=developer_available,
        run_tester=run_tester,
        run_repair=run_repair,
        diagnose_failure=diagnose_failure,
        preflight_tester=preflight_tester,
        test_retry=test_retry,
    )
    restored: PilotState | None = None
    approved: PilotState | None = None
    failure: PilotTesterSnapshot | None = None
    result: PilotWorkflowResult | None = None

    def stop(quality: PilotQualityResult) -> _Flow:
        nonlocal result
        result = PilotWorkflowResult(quality)
        return _Flow(run=quality.developer_run, next_node=END)

    def restore(state: _Flow) -> _Flow:
        nonlocal restored
        run = state["run"]
        saved = read_pilot_state(run)
        if (
            saved.developer_status != "ready"
            or saved.is_direct != steps.direct
            or not saved.candidate_tree
        ):
            raise TaskConflictError("验收阶段或开发方式已变化")
        if review_retry is not None and run == developer_run:
            if not saved.test or saved.test.state != "passed":
                raise TaskConflictError("续审须对应已通过的原独测，不重新派发独测")
        if saved.test and test_retry is None:
            return after_test(saved)
        restored = saved
        return _Flow(run=run, next_node="preflight")

    def preflight(state: _Flow) -> _Flow:
        nonlocal restored, approved
        run = state["run"]
        saved, restored = restored, None
        if saved is None or saved.developer_run != run or not saved.candidate_tree:
            raise TaskConflictError("预检缺少原候选")
        blocked = steps.preflight(saved, test_retry)
        if saved.test is None:
            reason = (
                describe_test_block(blocked.test_results or (), blocked.preflight_reason)
                if blocked
                else None
            )
            save_preflight(run, saved.candidate_tree, steps.checks, reason)
        if blocked:
            return stop(blocked)
        approved = saved
        return _Flow(run=run, next_node="tester")

    def tester(state: _Flow) -> _Flow:
        nonlocal approved, test_retry
        run = state["run"]
        current, approved = approved, None
        if (
            current is None
            or current.developer_run != run
            or get_config()["metadata"]["langgraph_node"] != "tester"
        ):
            raise TaskConflictError("独测缺少本轮预检")
        retry, test_retry = test_retry, None

        def consume(candidate: PilotDeveloperRun, attempt: PilotTestRetry | None) -> bool:
            nonlocal current
            if current is None or candidate != run or attempt != retry:
                return False
            current = None
            return True

        try:
            token = _claiming.set(consume)
            try:
                if retry is None:
                    test = entry.claim_pilot_tester(
                        developer_run=run,
                        check_ids=tuple(item.check_id for item in steps.checks),
                        authorized=authorized,
                        role_available=tester_available,
                        preflight_tree=current.candidate_tree,
                        checks=steps.checks,
                    )
                else:
                    test = claim_pilot_test_retry(
                        developer_run=run,
                        checks=steps.checks,
                        retry=retry,
                        authorized=authorized,
                        role_available=tester_available,
                    )
            finally:
                # 同时撤销 copy_context 持有的许可，异常退出也不能重放。
                current = None
                _claiming.reset(token)
            saved = execute_claimed_test(run, test)
        except _UNCERTAIN:
            pending = entry.find_pilot_tester_run(task_id=run.task_id)
            return stop(PilotQualityResult("unknown", run, pending.run if pending else None))
        return after_test(saved)

    def execute_claimed_test(current: PilotDeveloperRun, test_run: PilotTesterRun) -> PilotState:
        failure: LiteralString = "pilot.tester.check.unconfirmed"
        try:
            with open_pilot_test_checks(
                test_run, steps.checks, sandbox_mailbox=sandbox_mailbox
            ) as session:

                def started() -> None:
                    nonlocal failure
                    entry.record_pilot_tester_stage(run=test_run, status="started")
                    failure = "pilot.tester.check.unconfirmed"
                    session.activate()
                    failure = "pilot.tester.execution.unconfirmed"

                failure = "pilot.tester.execution.unconfirmed"
                report = run_tester(test_run, session.name, started)
                failure = "pilot.tester.check.unconfirmed"

            failure = "pilot.tester.report.unconfirmed"
            if not isinstance(report, str) or len(report) > 16_384:
                raise ValueError("原生测试 Agent 回执格式无效")
            status = parse_role_output(PilotTesterReport, report).status
            failure = "pilot.tester.receipt.unconfirmed"
            evidence = session.verified_results
            entry.record_pilot_tester_stage(
                run=test_run,
                status=status,
                report=report,
                report_origin_verified=True,
                execution_stopped=True,
                verified_results=evidence,
            )
            saved = read_pilot_state(current, recorded_only=True)
            snapshot = saved.test
            expected = resolve_test_state(status, evidence, expected=len(test_run.check_ids))
            if snapshot is None or snapshot.run != test_run or snapshot.state != expected:
                raise TaskConflictError("无法回查本次独测签收状态")
            return saved
        except Exception as error:
            _log_test_error(test_run, failure, error)
            if isinstance(error, PilotNativeRunError):
                raise UnconfirmedResultError("原生测试调用结果待核实") from None
            raise

    def after_test(saved: PilotState) -> _Flow:
        """复用原调用和新签收走同一条路，进度不替代已签收结果。"""
        nonlocal failure, result
        run, snapshot = saved.developer_run, saved.test
        if snapshot is None:
            raise TaskConflictError("缺少原独测调用")
        test = snapshot.run
        if snapshot.state in ("claimed", "started"):
            return stop(PilotQualityResult("unknown", run, test))
        if snapshot.results is not None or snapshot.state == "passed":
            verify_pilot_check_plan(test, steps.checks)
        if snapshot.state == "passed":
            from .pilot_pages import page_statuses

            with read_task_store() as db:
                if db is None:
                    raise TaskConflictError("无法读取已通过独测的候选")
                _verify_tested_tree(db, test)
                if any(item.pending for item in page_statuses(db, test)):
                    return stop(PilotQualityResult("passed_waiting_review", run, test))
            result = PilotWorkflowResult(PilotQualityResult("passed_waiting_review", run, test))
            return _Flow(run=run, next_node="review" if review is not None else END)
        if saved.phase == "repair" and not steps.direct:
            failure = snapshot
            return _Flow(run=run, next_node="repair")
        status: PilotQualityStatus = "blocked" if snapshot.state == "blocked" else "failed"
        return stop(PilotQualityResult(status, run, test, snapshot.results))

    def audit(state: _Flow) -> _Flow:
        nonlocal result
        if review is None or result is None or result.quality.status != "passed_waiting_review":
            raise TaskConflictError("只读审查缺少原独测签收")
        result = review(result.quality)
        can_repair = (
            not steps.direct
            and not result.is_retry_replay
            and result.review is not None
            and result.review.state == "defects"
            and result.review.defect is not None
        )
        return _Flow(run=state["run"], next_node="repair" if can_repair else END)

    def repair(state: _Flow) -> _Flow:
        nonlocal result, failure
        if steps.direct:
            raise TaskConflictError("直连候选不得启动原生返修")
        if failure is not None:
            repaired = steps.repair(state["run"], failure)
            failure = None
        elif result and audit_repair is not None:
            repaired = _repair_review_defect(result, audit_repair)
        else:
            raise TaskConflictError("缺少同一调用的返修依据")
        if isinstance(repaired, PilotQualityResult):
            previous = result.review if result and repaired.test_run else None
            result = PilotWorkflowResult(repaired, previous)
            return _Flow(run=repaired.developer_run, next_node=END)
        result = None
        return _Flow(run=repaired, next_node="restore")

    def route(state: _Flow) -> str:
        return state["next_node"]

    graph = StateGraph(_Flow)
    graph.add_edge(START, "restore")
    graph.add_node("restore", restore)
    graph.add_conditional_edges("restore", route, ["preflight", "review", "repair", END])
    graph.add_node("preflight", preflight)
    graph.add_conditional_edges("preflight", route, ["tester", END])
    graph.add_node("tester", tester)
    graph.add_conditional_edges("tester", route, ["review", "repair", END])
    graph.add_node("review", audit)
    graph.add_conditional_edges("review", route, ["repair", END])
    graph.add_node("repair", repair)
    graph.add_conditional_edges("repair", route, ["restore", END])
    with steps.guard_candidate():
        graph.compile().invoke(_Flow(run=developer_run, next_node="restore"))
        if result is None:
            raise TaskConflictError("验收图缺少终态回执")
        if steps.direct and review is not None:
            # 在解锁前记录本轮直连快照，防止接回或再次预检覆盖本次结果。
            return replace(result, direct_state=read_pilot_state(developer_run, recorded_only=True))
        return result
