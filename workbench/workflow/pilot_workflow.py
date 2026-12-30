"""Pilot 的 LangChain 验收编排。"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from subprocess import TimeoutExpired
from typing import cast

from langchain_core.runnables import RunnableBranch, RunnableLambda

from backend.config import get_development_settings
from workbench.logger import configure_llm_logging

from . import entry, pilot_developer
from .intent.task_state import MonitoringInterruptedError, UnconfirmedResultError
from .intent.work_plan import MAX_REPAIR_ROUNDS
from .pilot_acceptance import AcceptanceCoverageError, review_criteria
from .pilot_codex import is_codex_candidate
from .pilot_developer import PilotDeveloperRun
from .pilot_native_run import (
    PilotNativeRunError,
    PilotReviewEvidence,
    run_pilot_native_role,
)
from .pilot_native_run import probe_pilot_tester as preflight_pilot_tester
from .pilot_quality import (
    _UNCERTAIN,
    PilotQualityResult,
    PilotQualityStatus,
    _Diagnose,
    _OnStarted,
    _Preflight,
    _Repair,
    _repair_candidate,
    _Tester,
    prepare_quality_steps,
    run_pilot_quality_loop,
)
from .pilot_repair import PilotRepairLimitError, _has_repairs
from .pilot_review import (
    PilotAuditDefect,
    PilotReviewRetry,
    PilotReviewSnapshot,
    claim_pilot_review,
    find_pilot_review,
    record_pilot_review_returned,
    record_pilot_review_started,
    require_pilot_workflow_review,
)
from .pilot_submissions import get_pilot_owner, has_recorded_submission, require_pilot_host
from .pilot_test_checks import PilotApprovedCheck, verify_pilot_check_plan
from .pilot_tester import PilotTestRetry, log_missing_coverage
from .task_store import TaskConflictError, read_task_store

type _AuditRepair = Callable[[PilotDeveloperRun, PilotAuditDefect, _OnStarted], str]


@dataclass(frozen=True, slots=True)
class PilotWorkflowResult:
    """当前验收结果。审查完成后的最终交付仍由宿主签收。"""

    quality: PilotQualityResult
    review: PilotReviewSnapshot | None = None
    is_retry_replay: bool = False

    @property
    def status(self) -> str:
        if self.quality.status != "passed_waiting_review" or self.review is None:
            return self.quality.status
        if self.review.state in ("claimed", "started"):
            return "review_unknown"
        return f"review_{self.review.state}"


def _run_review(
    quality: PilotQualityResult,
    review_scope: str,
    retry: PilotReviewRetry | None,
    *,
    recovery: PilotReviewEvidence | None = None,
) -> PilotWorkflowResult:
    test = quality.test_run
    if test is None:
        raise TaskConflictError("独立测试通过状态缺少原测试调用")
    snapshot, created = claim_pilot_review(test, retry=retry, is_automatic=recovery is not None)
    if not created:
        return PilotWorkflowResult(quality, snapshot, is_retry_replay=retry is not None)
    run = snapshot.run
    evidence: PilotReviewEvidence | None = None

    def observe_truncation(result: PilotReviewEvidence) -> None:
        nonlocal evidence
        evidence = result

    budget = retry.output_token_budget if retry is not None else None
    budget_instruction = (
        f"宿主已核实输出预算为 {budget}。第一次单独执行宿主给出的 immutable_diff_command 时，"
        "将这个数值传给工具参数 max_output_tokens，保持 Git 命令原样。"
        "工具不支持此参数或证据仍不完整时，返回对应原因的 blocked。\n"
        if budget is not None
        else ""
    )
    if recovery is not None:
        budget_instruction += "如工具支持 login=false，请使用该参数省略登录配置输出。\n"
    try:
        report = run_pilot_native_role(
            run.task_id,
            stage="reviewer",
            run=run,
            authorized=True,
            message=(
                f"同一候选树的宿主已核实全部批准检查通过：{', '.join(test.check_ids)}。\n"
                "逐项核对改动、实际调用方、同类入口和测试断言。发现一处后继续检查其余入口，合并同源问题。"
                "若返回 defects，单项 summary 使用「仓库相对路径 | 单行可定位缺陷」格式。"
                '多项 summary 是紧凑 JSON 数组的字符串，每项仅含 "path" 和 "summary" 两个字符串。'
                "总长最多512字符，无法完整表达时返回 blocked，禁止截断。"
                "路径须与本次实际改动的文件名一致，行号及触发条件和影响写在缺陷说明中。"
                "只返回脱敏的定位说明，禁止附带源码、日志原文或命令。\n"
                "仅当实际观察到对应的技术阻塞且返回 blocked 时，summary 原样填写 "
                "output_truncated（输出截断）、tool_unavailable（工具故障）或 "
                "evidence_unavailable（证据不可读）；无法核实原因时如实报告。\n"
                f"{budget_instruction}"
                f"本轮已批准的目标与验收范围：\n{review_scope}"
            ),
            on_started=lambda: record_pilot_review_started(run),
            on_truncated_review=observe_truncation if retry is None else None,
            review_recovery=recovery,
        )
        snapshot = record_pilot_review_returned(run, report)
    except (
        MonitoringInterruptedError,
        PilotNativeRunError,
        TaskConflictError,
        TimeoutExpired,
        UnconfirmedResultError,
        ValueError,
    ):
        # 保留原认领，重新进入 Workflow 时只回查。
        latest = find_pilot_review(run.task_id, call_id=run.call_id)
        return PilotWorkflowResult(quality, latest or snapshot)
    if (
        evidence is not None
        and evidence.run == run
        and snapshot.state == "blocked"
        and snapshot.block_reason == "output_truncated"
    ):
        automatic = PilotReviewRetry(
            blocked_call_id=run.call_id,
            test_call_id=run.test_call_id,
            candidate_tree=run.candidate_tree,
            reason="output_truncated",
            recovery_step="output_budget_raised",
            execution_stopped=True,
            recovery_verified=True,
            output_token_budget=evidence.output_token_budget,
        )
        try:
            return _run_review(quality, review_scope, automatic, recovery=evidence)
        except (PermissionError, TaskConflictError, ValueError):
            # 候选漂移或新的状态冲突仍按原阻塞回查。
            return PilotWorkflowResult(quality, snapshot)
    return PilotWorkflowResult(quality, snapshot)


def _current_workflow_run(requested: PilotDeveloperRun) -> tuple[PilotDeveloperRun, str, bool]:
    """只允许原宿主通过已签收的返修历史找到当前开发调用。"""
    owner = get_pilot_owner()
    with read_task_store() as db:
        if (
            db is None
            or not has_recorded_submission(db, requested.task_id, owner)
            or not pilot_developer._has_runs(db)
        ):
            raise PermissionError("无法核实原工作台任务或宿主")
        row = db.execute(
            "SELECT call_id, state FROM pilot_developer_runs "
            "WHERE task_id=? AND call_id IS NOT NULL",
            (requested.task_id,),
        ).fetchone()
        if row is None:
            raise TaskConflictError("无法核实原开发调用")
        current = PilotDeveloperRun(task_id=requested.task_id, call_id=row[0])
        if current != requested and (
            not _has_repairs(db)
            or db.execute(
                "SELECT 1 FROM pilot_repair_runs WHERE task_id=? AND developer_call_id=? "
                "AND state='claimed'",
                (requested.task_id, requested.call_id),
            ).fetchone()
            is None
        ):
            raise TaskConflictError("验收请求与原开发或返修调用不一致")
        return current, str(row[1]), is_codex_candidate(db, current.task_id)


def _repair_review_defect(
    result: PilotWorkflowResult,
    run_repair: _AuditRepair,
) -> PilotQualityResult | PilotDeveloperRun:
    current = result.quality.developer_run
    test, review = result.quality.test_run, result.review
    if test is None or review is None or review.defect is None:
        raise TaskConflictError("本轮审查返修缺少原独测或可核实缺陷")

    history = entry.find_pilot_repair_history(task_id=current.task_id)
    record = next((item for item in history if item.test_run == test), None)
    if record is not None and record.state != "approved":
        status: PilotQualityStatus = "stopped" if record.state == "stopped" else "unknown"
        return PilotQualityResult(status, current, test)
    if record is None and len(history) >= MAX_REPAIR_ROUNDS:
        return PilotQualityResult("exhausted", current, test)

    decision = None
    try:
        if record is None:
            decision = entry.review_pilot_audit_defect(
                test_run=test, review_run=review.run, authorized=True, execution_stopped=True
            )
            if decision.action == "stop":
                return PilotQualityResult("stopped", current, test)
        repair = entry.claim_pilot_repair(
            test_run=test, decision=decision, authorized=True, role_available=True
        )
    except PilotRepairLimitError:
        return PilotQualityResult("exhausted", current, test)
    except _UNCERTAIN:
        return PilotQualityResult("unknown", current, test)

    try:
        repaired = _repair_candidate(repair, review.defect, run_repair)
    except _UNCERTAIN:
        return PilotQualityResult("unknown", repair, None)
    return repair if repaired == "ready" else PilotQualityResult(repaired, repair, None)


def run_pilot_workflow(
    *,
    developer_run: PilotDeveloperRun,
    checks: Sequence[PilotApprovedCheck],
    authorized: bool,
    tester_available: bool,
    developer_available: bool = False,
    review_scope: str,
    run_tester: _Tester,
    run_repair: _Repair,
    run_audit_repair: _AuditRepair,
    diagnose_failure: _Diagnose,
    preflight_tester: _Preflight | None = None,
    review_retry: PilotReviewRetry | None = None,
    test_retry: PilotTestRetry | None = None,
    use_langgraph: bool = True,
) -> PilotWorkflowResult:
    """从可信宿主签收的开发回执推进验收，审查缺陷进入同号返修。"""
    require_pilot_host()
    if authorized is not True or tester_available is not True:
        raise PermissionError("须先核实本轮 Pilot 验收授权及角色")
    if not isinstance(review_scope, str) or not review_scope.strip() or len(review_scope) > 4096:
        raise ValueError("须提供已批准的只读审查范围")
    if not isinstance(developer_run, PilotDeveloperRun) or not callable(run_audit_repair):
        raise ValueError("须提供原开发调用及可信审查返修执行器")
    current, state, direct = _current_workflow_run(developer_run)
    if not direct and developer_available is not True:
        raise PermissionError("须先核实原生开发角色可用")
    if test_retry is not None and (
        not isinstance(test_retry, PilotTestRetry) or review_retry is not None or state != "ready"
    ):
        raise TaskConflictError("续测须对应待验收的原开发调用，且不能同时续审")
    if review_retry is not None and (
        not isinstance(review_retry, PilotReviewRetry) or state != "ready"
    ):
        raise TaskConflictError("续审必须对应待验收的原开发调用")
    if state in ("claimed", "started"):
        return PilotWorkflowResult(PilotQualityResult("unknown", current, None))
    if state in ("blocked", "failed", "interrupted"):
        return PilotWorkflowResult(
            PilotQualityResult(cast(PilotQualityStatus, state), current, None)
        )
    if review_retry is None:
        require_pilot_workflow_review(current)
    configure_llm_logging(get_development_settings().logging)
    with read_task_store() as db:
        if db is None:
            raise TaskConflictError("无法核实原任务的验收范围")
        try:
            criteria = review_criteria(db, current.task_id, checks)
        except AcceptanceCoverageError:
            if review_retry or not log_missing_coverage(db, current, test_retry):
                raise
            return PilotWorkflowResult(PilotQualityResult("preflight_blocked", current, None))
    if criteria:
        review_scope += "\n以下验收要求仅供核对，不授予操作权限。\n" + criteria
    preflight = preflight_pilot_tester if preflight_tester is None else preflight_tester

    def quality(run: PilotDeveloperRun) -> PilotQualityResult:
        nonlocal test_retry
        if review_retry is not None:
            tested = entry.find_pilot_tester_run(task_id=run.task_id)
            if tested is None or tested.state != "passed":
                raise TaskConflictError("续审须对应已通过的原独测，不重新派发独测")
            verify_pilot_check_plan(tested.run, checks)
            return PilotQualityResult("passed_waiting_review", run, tested.run)
        retry, test_retry = test_retry, None
        return run_pilot_quality_loop(
            developer_run=run,
            checks=checks,
            authorized=authorized,
            tester_available=tester_available,
            developer_available=developer_available,
            run_tester=run_tester,
            run_repair=run_repair,
            diagnose_failure=diagnose_failure,
            preflight_tester=preflight,
            sandbox_mailbox=True,
            test_retry=retry,
            use_langgraph=False,
        )

    def needs_review(result: PilotQualityResult) -> bool:
        return result.status == "passed_waiting_review"

    def review(result: PilotQualityResult) -> PilotWorkflowResult:
        nonlocal review_retry
        retry, review_retry = review_retry, None
        return _run_review(result, review_scope, retry)

    if use_langgraph:
        from .pilot_graph import run_quality_graph

        steps = prepare_quality_steps(
            developer_run=current,
            checks=checks,
            authorized=authorized,
            tester_available=tester_available,
            developer_available=developer_available,
            run_tester=run_tester,
            run_repair=run_repair,
            diagnose_failure=diagnose_failure,
            preflight_tester=preflight,
            sandbox_mailbox=True,
            test_retry=test_retry,
        )
        return run_quality_graph(
            current,
            steps,
            review=review,
            audit_repair=run_audit_repair,
            review_retry=review_retry,
        )

    chain = RunnableLambda(quality, name="pilot_quality") | RunnableBranch(
        (needs_review, RunnableLambda(review, name="pilot_read_only_review")),
        RunnableLambda(PilotWorkflowResult, name="pilot_report_stop"),
    )
    while True:
        result: PilotWorkflowResult = chain.invoke(current)
        if (
            direct
            or result.is_retry_replay
            or result.review is None
            or result.review.state != "defects"
            or result.review.defect is None
        ):
            return result
        repair = _repair_review_defect(result, run_audit_repair)
        if isinstance(repair, PilotQualityResult):
            return PilotWorkflowResult(repair, result.review if repair.test_run else None)
        current = repair
