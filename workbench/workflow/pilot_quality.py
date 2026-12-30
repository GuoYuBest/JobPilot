"""桌面宿主在原工作台任务内串接独测、Pilot 复核和有限返修。"""

import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from subprocess import TimeoutExpired
from typing import Literal, LiteralString

from workbench.agents.pilot_developer import PilotDeveloperReport
from workbench.agents.pilot_investigation import PilotInvestigation
from workbench.agents.pilot_tester import PilotTestReason, PilotTestResult
from workbench.logger.llm_log import log_pilot_stage

from . import pilot_developer as developer
from .intent.output_schema import parse_role_output
from .intent.task_state import MonitoringInterruptedError, UnconfirmedResultError
from .intent.work_plan import MAX_REPAIR_ROUNDS
from .pilot_native_run import PilotNativeProtocolError, PilotNativeStorageError
from .pilot_repair import (
    PilotRepairLimitError,
    PilotRepairRecord,
    PilotRepairReview,
    _has_repairs,
    require_pilot_repair_checks,
)
from .pilot_state import PilotState
from .pilot_submissions import get_pilot_owner, has_recorded_submission, require_pilot_host
from .pilot_test_checks import (
    PilotApprovedCheck,
    _execute_check,
    _validate_checks,
    verify_pilot_test_retry_plan,
    verify_preflight_check_plan,
)
from .pilot_tester import (
    PilotTesterRun,
    PilotTesterSnapshot,
    PilotTestRetry,
    _blocked_test_for_retry,
    _candidate_tree,
    _configure_test_launch,
    _configure_test_logging,
    _ready_development,
    describe_test_block,
    log_missing_coverage,
)
from .task_store import TaskConflictError, read_task_store

type PilotQualityStatus = Literal[
    "passed_waiting_review",
    "preflight_blocked",
    "stopped",
    "needs_diagnosis",
    "blocked",
    "unknown",
    "failed",
    "interrupted",
    "exhausted",
]


@dataclass(frozen=True, slots=True)
class PilotDefect:
    """宿主针对已验证失败项核实的原范围内缺陷。"""

    check_id: str
    path: str
    summary: str


@dataclass(frozen=True, slots=True)
class PilotQualityResult:
    """当前交接点。测试通过只允许转交独立只读审查。"""

    status: PilotQualityStatus
    developer_run: developer.PilotDeveloperRun
    test_run: PilotTesterRun | None
    test_results: tuple[PilotTestResult, ...] | None = None
    preflight_reason: PilotTestReason | None = None


type _OnStarted = Callable[[], None]
type _Preflight = Callable[[], bool | PilotTestReason]
type _Tester = Callable[[PilotTesterRun, str, _OnStarted], str]
type _Repair = Callable[[developer.PilotDeveloperRun, PilotDefect, _OnStarted], str]
type _Diagnose = Callable[[PilotTesterSnapshot], PilotDefect | None]
type _InvestigationObserver = Callable[[developer.PilotDeveloperRun, PilotInvestigation], None]
_signed_investigation: ContextVar[_InvestigationObserver | None] = ContextVar(
    "signed_investigation", default=None
)
_UNCERTAIN = (MonitoringInterruptedError, TimeoutExpired, UnconfirmedResultError)


class PilotQualityProtocolError(RuntimeError):
    """宿主连接或角色运行结果未核实，保留当前阶段。"""


def _log_test_error(run: PilotTesterRun, event: LiteralString, error: Exception) -> None:
    """仅关联已认领的调用。异常可能含原始回执或命令，不能交给日志处理器。"""
    if isinstance(error, (sqlite3.Error, PilotNativeStorageError)):
        event = "pilot.tester.storage.unconfirmed"
    elif isinstance(
        error,
        (
            PilotQualityProtocolError,
            PilotNativeProtocolError,
            ConnectionError,
            EOFError,
            TimeoutExpired,
        ),
    ):
        event = "pilot.tester.communication.unconfirmed"
    try:
        log_pilot_stage(event, request_id=run.task_id)
    except Exception:
        error.add_note("独测异常分类未确认写入")


type _ConsumeClaim = Callable[[developer.PilotDeveloperRun, PilotTestRetry | None], bool]
_claiming: ContextVar[_ConsumeClaim | None] = ContextVar("claiming", default=None)


def is_claiming_candidate(
    run: developer.PilotDeveloperRun, retry: PilotTestRetry | None = None
) -> bool:
    """认领事务只消费当前验收图 tester 节点的一次许可。"""
    consume = _claiming.get()
    return consume is not None and consume(run, retry)


def _verify_defect(
    snapshot: PilotTesterSnapshot,
    defect: PilotDefect,
    approved: PilotRepairRecord | None,
) -> str:
    failed = tuple(item.check_id for item in snapshot.results or () if item.outcome == "failed")
    if (
        not isinstance(defect, PilotDefect)
        or defect.check_id not in failed
        or not isinstance(defect.path, str)
        or not isinstance(defect.summary, str)
        or not defect.summary
        or defect.summary != defect.summary.strip()
        or defect.summary.splitlines() != [defect.summary]
    ):
        raise ValueError("返修诊断须指向本轮已验证的失败项及已定位的缺陷")
    diagnosis = f"{defect.check_id} · {defect.path} · {defect.summary}"
    if len(diagnosis) > 512 or diagnosis.splitlines() != [diagnosis]:
        raise ValueError("返修诊断须是限长单行脱敏说明")
    run = snapshot.run
    with read_task_store() as db:
        if db is None:
            raise TaskConflictError("无法读取原开发候选")
        _verify_tested_tree(db, run)
        scope = db.execute(
            "SELECT allowed_paths FROM pilot_developer_runs "
            "WHERE task_id=? AND call_id=? AND state='ready'",
            (run.task_id, run.developer_call_id),
        ).fetchone()
        if scope is None:
            raise TaskConflictError("无法核实原开发调用的授权范围")
        allowed = developer._checked_paths(developer._PATHS.validate_json(scope[0], strict=True))
        if not developer._checked_paths((defect.path,)) <= allowed:
            raise PermissionError("返修诊断路径不在原开发授权范围内")
        if approved is not None:
            expected = PilotRepairReview(
                test_run=run,
                round_number=approved.round_number,
                failed_check_ids=failed,
                diagnosis=diagnosis,
            )
            row = db.execute(
                "SELECT review_digest FROM pilot_repair_runs "
                "WHERE task_id=? AND test_call_id=? AND state='approved'",
                (run.task_id, run.call_id),
            ).fetchone()
            if row != (developer._digest(expected),):
                raise TaskConflictError("恢复返修所用诊断与总控已核对的诊断不一致")
    return diagnosis


def _verify_tested_tree(db: sqlite3.Connection, run: PilotTesterRun) -> None:
    baseline, reported = _ready_development(db, run.task_id, run.developer_call_id)
    if (
        _candidate_tree(db, run.task_id, run.developer_call_id, baseline, reported)
        != run.candidate_tree
    ):
        raise TaskConflictError("工作树与已独测的候选不一致")


def _repair_candidate[Defect](
    run: developer.PilotDeveloperRun,
    defect: Defect,
    run_repair: Callable[[developer.PilotDeveloperRun, Defect, _OnStarted], str],
) -> Literal["ready", "blocked", "failed"]:
    from . import entry

    def started() -> None:
        entry.record_pilot_developer_stage(run=run, status="started")

    pilot_quality_repair_paths(run)
    report = run_repair(run, defect, started)
    if not isinstance(report, str) or len(report) > 16_384:
        raise ValueError("原生开发 Agent 回执格式无效")
    parsed = parse_role_output(PilotDeveloperReport, report)
    entry.record_pilot_developer_stage(
        run=run, status=parsed.status, report=report, execution_stopped=True
    )
    observer = _signed_investigation.get()
    if observer is not None and parsed.status == "ready" and parsed.investigation is not None:
        observer(run, parsed.investigation)
    return parsed.status


def pilot_quality_repair_paths(run: developer.PilotDeveloperRun) -> tuple[str, ...]:
    """启动前向原宿主提供本次返修沿用的实际写入清单。"""
    paths = developer.verify_pilot_developer_launch(run=run, authorized=True)
    with read_task_store() as db:
        if (
            db is None
            or not has_recorded_submission(db, run.task_id, get_pilot_owner())
            or not developer._has_runs(db)
            or not _has_repairs(db)
        ):
            raise PermissionError("无法核实原生返修调用归属")
        row = db.execute(
            "SELECT d.baseline_commit, r.reported_paths, r.reviewed_tree, "
            "r.developer_call_id "
            "FROM pilot_developer_runs d "
            "JOIN pilot_repair_runs r ON r.task_id=d.task_id AND r.repair_call_id=d.call_id "
            "WHERE d.task_id=? AND d.call_id=? AND d.state='claimed' AND r.state='claimed'",
            (run.task_id, run.call_id),
        ).fetchone()
        if row is None:
            raise TaskConflictError("无法核实原生返修认领")
        baseline, reported, reviewed_tree, source_call_id = row
        if _candidate_tree(db, run.task_id, source_call_id, baseline, reported) != reviewed_tree:
            raise TaskConflictError("待返修的工作树与总控复核的候选不一致")
    return paths


@dataclass(frozen=True, slots=True)
class _QualitySteps:
    """当前请求的预检与返修回调，不接受外部传入的独测快照。"""

    checks: tuple[PilotApprovedCheck, ...]
    direct: bool
    preflight: Callable[[PilotState, PilotTestRetry | None], PilotQualityResult | None]
    repair: Callable[
        [developer.PilotDeveloperRun, PilotTesterSnapshot],
        developer.PilotDeveloperRun | PilotQualityResult,
    ]

    @contextmanager
    def guard_candidate(self) -> Iterator[None]:
        """直连共用独立文件锁，避免两个入口在认领前重复检查。进程退出即释放。"""
        from .intent.task_state import WorkspaceBusyError
        from .workspace_write import _lock_workspace, workspace_scope

        if not self.direct:
            yield
            return
        scope = f"verify/{workspace_scope(developer._ROOT)}"
        try:
            with _lock_workspace(scope):
                yield
        except WorkspaceBusyError as error:
            raise TaskConflictError("已有直连验收在执行，请回查原任务") from error


def _prepare_quality_steps(
    *,
    developer_run: developer.PilotDeveloperRun,
    checks: Sequence[PilotApprovedCheck],
    authorized: bool,
    tester_available: bool,
    developer_available: bool = False,
    run_tester: _Tester,
    run_repair: _Repair,
    diagnose_failure: _Diagnose,
    preflight_tester: _Preflight | None = None,
    test_retry: PilotTestRetry | None = None,
) -> _QualitySteps:
    from . import entry
    from .pilot_acceptance import AcceptanceCoverageError, check_coverage
    from .pilot_codex import is_codex_candidate
    from .pilot_state import validate_preflight
    from .pilot_test_checks import bind_check_plan
    from .pilot_tester import _IDS, _RESULTS, _read_run
    from .task_store import lock_task_store

    require_pilot_host()
    if authorized is not True or tester_available is not True:
        raise PermissionError("须先核实本轮质量交接授权和原生测试角色可用")
    if (
        not isinstance(developer_run, developer.PilotDeveloperRun)
        or not all(callable(callback) for callback in (run_tester, run_repair, diagnose_failure))
        or (preflight_tester is not None and not callable(preflight_tester))
        or (
            test_retry is not None
            and (
                not isinstance(test_retry, PilotTestRetry)
                or test_retry.execution_stopped is not True
                or test_retry.recovery_verified is not True
            )
        )
    ):
        raise ValueError("质量交接须提供原开发调用和可信宿主回调")
    approved_checks = tuple(checks)
    if not approved_checks or not all(
        isinstance(check, PilotApprovedCheck) for check in approved_checks
    ):
        raise ValueError("质量交接须提供原检查清单")
    task_id = developer_run.task_id
    with read_task_store() as db:
        if db is None:
            raise TaskConflictError("无法读取原开发调用")
        _ready_development(db, task_id, developer_run.call_id)
        direct = is_codex_candidate(db, task_id)
        if not direct and developer_available is not True:
            raise PermissionError("须先核实原生开发角色可用")
        try:
            check_coverage(db, task_id, approved_checks)
        except AcceptanceCoverageError:
            log_missing_coverage(db, developer_run, test_retry)
            raise

    def preflight(saved: PilotState, retry: PilotTestRetry | None) -> PilotQualityResult | None:
        current = saved.developer_run
        # 无探针的入口也要先校验，避免首次成功检查点绑定无效清单。
        check_ids = _IDS.validate_python(
            tuple(item.check_id for item in approved_checks), strict=True
        )
        _validate_checks(developer._ROOT, check_ids, approved_checks)
        early_checks = (
            tuple(check for check in approved_checks if check.before_tester_claim)
            if retry is None
            else ()
        )
        with read_task_store() as db:
            if db is None:
                raise TaskConflictError("无法读取原开发调用")
            baseline, reported = _ready_development(db, task_id, current.call_id)
            tree = _candidate_tree(db, task_id, current.call_id, baseline, reported)
            if retry is not None:
                previous = _blocked_test_for_retry(db, current, retry)
                if (
                    not saved.test
                    or previous.run != saved.test.run
                    or previous.state != saved.test.state
                ):
                    raise TaskConflictError("预检期间独测调用发生变化")
                if tree != previous.run.candidate_tree:
                    raise TaskConflictError("原独测候选内容已变化")
                verify_pilot_test_retry_plan(db, previous, approved_checks)
            else:
                if tree != saved.candidate_tree or _read_run(db, task_id) is not None:
                    raise TaskConflictError("预检期间独测调用或候选发生变化")
                validate_preflight(db, current, tree, approved_checks)
                verify_preflight_check_plan(db, task_id, approved_checks)
                require_pilot_repair_checks(db, current, check_ids, tree)
        if preflight_tester is not None:
            probe = preflight_tester()
            if probe is not True:
                _configure_test_logging()
                failure = probe if isinstance(probe, str) else None
                stage = "retry" if retry else "initial"
                reason = describe_test_block((), failure)
                log_pilot_stage(f"pilot.preflight.{stage}.{reason}.blocked", request_id=task_id)
                return PilotQualityResult(
                    "preflight_blocked", current, None, preflight_reason=failure
                )
        if retry is None:
            _configure_test_launch()
        if preflight_tester is not None or early_checks:
            results = tuple(_execute_check(developer._ROOT, check) for check in early_checks)
            with read_task_store() as db:
                if db is None:
                    raise TaskConflictError("无法核实前置检查后的候选")
                if _candidate_tree(db, task_id, current.call_id, baseline, reported) != tree:
                    raise TaskConflictError("候选在前置检查期间变化")
            if any(result.outcome != "passed" for result in results):
                failed = any(item.outcome == "failed" for item in results)
                if direct and failed:
                    with lock_task_store() as db, db:
                        db.execute("BEGIN IMMEDIATE")
                        _ready_development(db, task_id, current.call_id)
                        if _read_run(db, task_id) is not None:
                            raise TaskConflictError("已认领独测，不能覆盖原预检")
                        bind_check_plan(db, task_id, approved_checks)
                        db.execute(
                            "UPDATE pilot_codex_candidates SET preflight=? "
                            "WHERE call_id=? AND tree=?",
                            (_RESULTS.dump_json(results).decode(), current.call_id, tree),
                        )
                reason = describe_test_block(results)
                log_pilot_stage(f"pilot.preflight.initial.{reason}.blocked", request_id=task_id)
                return PilotQualityResult("preflight_blocked", current, None, results)
        return None

    def repair(
        current: developer.PilotDeveloperRun, snapshot: PilotTesterSnapshot
    ) -> developer.PilotDeveloperRun | PilotQualityResult:
        test_run = snapshot.run
        history = entry.find_pilot_repair_history(task_id=task_id)
        record = next((item for item in history if item.test_run == test_run), None)
        if record is not None and record.state != "approved":
            status: PilotQualityStatus = "stopped" if record.state == "stopped" else "unknown"
            return PilotQualityResult(status, current, test_run)
        if record is None and len(history) >= MAX_REPAIR_ROUNDS:
            return PilotQualityResult("exhausted", current, test_run)

        defect = diagnose_failure(snapshot)
        if defect is None:
            return PilotQualityResult("needs_diagnosis", current, test_run)
        diagnosis = _verify_defect(snapshot, defect, record)
        decision = None
        if record is None:
            try:
                decision = entry.review_pilot_test_failure(
                    test_run=test_run,
                    diagnosis=diagnosis,
                    authorized=True,
                    execution_stopped=True,
                    require_failed_candidate=True,
                )
            except PilotRepairLimitError:
                return PilotQualityResult("exhausted", current, test_run)
            except _UNCERTAIN:
                return PilotQualityResult("unknown", current, test_run)
            if decision.action == "stop":
                return PilotQualityResult("stopped", current, test_run)

        current = entry.claim_pilot_repair(
            test_run=test_run, decision=decision, authorized=True, role_available=True
        )
        try:
            repair_status = _repair_candidate(current, defect, run_repair)
        except _UNCERTAIN:
            return PilotQualityResult("unknown", current, None)
        if repair_status != "ready":
            return PilotQualityResult(repair_status, current, None)
        return current

    return _QualitySteps(approved_checks, direct, preflight, repair)


def run_pilot_quality_loop(
    *,
    developer_run: developer.PilotDeveloperRun,
    checks: Sequence[PilotApprovedCheck],
    authorized: bool,
    tester_available: bool,
    developer_available: bool = False,
    run_tester: _Tester,
    run_repair: _Repair,
    diagnose_failure: _Diagnose,
    preflight_tester: _Preflight | None = None,
    sandbox_mailbox: bool = False,
    test_retry: PilotTestRetry | None = None,
) -> PilotQualityResult:
    """可信宿主接手整轮质量流程，原生回调核实角色、启动、回执来源和实际退出。

    执行器只能返回已核实的原始角色回执。结果不明须抛出 UnconfirmedResultError，
    回读原调用后才能继续。诊断由原宿主对受测版本和实际失败项核实。
    """
    from .pilot_graph import run_quality_graph

    return run_quality_graph(
        developer_run=developer_run,
        checks=checks,
        authorized=authorized,
        tester_available=tester_available,
        developer_available=developer_available,
        run_tester=run_tester,
        run_repair=run_repair,
        diagnose_failure=diagnose_failure,
        preflight_tester=preflight_tester,
        sandbox_mailbox=sandbox_mailbox,
        test_retry=test_retry,
    ).quality
