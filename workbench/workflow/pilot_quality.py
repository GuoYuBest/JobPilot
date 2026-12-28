"""桌面宿主在原工作台任务内串接独测、Pilot 复核和有限返修。"""

import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from subprocess import TimeoutExpired
from typing import Literal

from workbench.agents.pilot_developer import PilotDeveloperReport
from workbench.agents.pilot_tester import PilotTesterReport

from . import pilot_developer as developer
from .intent.output_schema import parse_role_output
from .intent.task_state import MonitoringInterruptedError, UnconfirmedResultError
from .intent.work_plan import MAX_REPAIR_ROUNDS
from .pilot_repair import PilotRepairLimitError, PilotRepairRecord, PilotRepairReview, _has_repairs
from .pilot_submissions import get_pilot_owner, has_recorded_submission, require_pilot_host
from .pilot_test_checks import PilotApprovedCheck, _validate_checks, open_pilot_test_checks
from .pilot_tester import PilotTesterRun, PilotTesterSnapshot, _candidate_tree, _ready_development
from .task_store import TaskConflictError, read_task_store
from .workspace_write import workspace_scope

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


type _OnStarted = Callable[[], None]
type _Tester = Callable[[PilotTesterRun, str, _OnStarted], str]
type _Repair = Callable[[developer.PilotDeveloperRun, PilotDefect, _OnStarted], str]
type _Diagnose = Callable[[PilotTesterSnapshot], PilotDefect | None]
_UNCERTAIN = (MonitoringInterruptedError, TimeoutExpired, UnconfirmedResultError)


def _test_candidate(
    developer_run: developer.PilotDeveloperRun,
    checks: tuple[PilotApprovedCheck, ...],
    run_tester: _Tester,
    *,
    sandbox_mailbox: bool,
) -> PilotTesterSnapshot:
    from . import entry

    check_ids = tuple(check.check_id for check in checks)
    _validate_checks(developer._ROOT, check_ids, checks)
    test_run = entry.claim_pilot_tester(
        developer_run=developer_run,
        check_ids=check_ids,
        authorized=True,
        role_available=True,
    )
    mailbox = (
        open_pilot_test_checks(test_run, checks, sandbox_mailbox=True)
        if sandbox_mailbox
        else open_pilot_test_checks(test_run, checks)
    )
    with mailbox as session:

        def started() -> None:
            entry.record_pilot_tester_stage(run=test_run, status="started")
            session.activate()

        report = run_tester(test_run, session.name, started)

    if not isinstance(report, str) or len(report) > 16_384:
        raise ValueError("原生测试 Agent 回执格式无效")
    status = parse_role_output(PilotTesterReport, report).status
    entry.record_pilot_tester_stage(
        run=test_run,
        status=status,
        report=report,
        report_origin_verified=True,
        execution_stopped=True,
        verified_results=session.verified_results,
    )
    snapshot = entry.find_pilot_tester_run(task_id=test_run.task_id)
    if snapshot is None or snapshot.run != test_run or snapshot.state != status:
        raise TaskConflictError("无法回查本次独测签收状态")
    return snapshot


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
    status = parse_role_output(PilotDeveloperReport, report).status
    entry.record_pilot_developer_stage(
        run=run, status=status, report=report, execution_stopped=True
    )
    return status


def pilot_quality_repair_paths(run: developer.PilotDeveloperRun) -> tuple[str, ...]:
    """启动前向原宿主提供本次返修沿用的实际写入清单。"""
    require_pilot_host()
    if not isinstance(run, developer.PilotDeveloperRun):
        raise ValueError("须提供已经认领的原生返修调用")
    with read_task_store() as db:
        if (
            db is None
            or not has_recorded_submission(db, run.task_id, get_pilot_owner())
            or not developer._has_runs(db)
            or not _has_repairs(db)
        ):
            raise PermissionError("无法核实原生返修调用归属")
        row = db.execute(
            "SELECT d.allowed_paths, d.baseline_commit, r.reported_paths, r.reviewed_tree, "
            "r.developer_call_id "
            "FROM pilot_developer_runs d "
            "JOIN pilot_repair_runs r ON r.task_id=d.task_id AND r.repair_call_id=d.call_id "
            "WHERE d.task_id=? AND d.call_id=? AND d.state='claimed' AND r.state='claimed'",
            (run.task_id, run.call_id),
        ).fetchone()
        writer = db.execute(
            "SELECT request_id FROM workspace_writers WHERE scope=?",
            (workspace_scope(developer._ROOT),),
        ).fetchone()
        if row is None or writer != (run.task_id,) or developer._current_commit() != row[1]:
            raise TaskConflictError("无法核实返修认领、工作区占用或 Git 基线")
        allowed, baseline, reported, reviewed_tree, source_call_id = row
        if _candidate_tree(db, run.task_id, source_call_id, baseline, reported) != reviewed_tree:
            raise TaskConflictError("待返修的工作树与总控复核的候选不一致")
        paths = developer._checked_paths(developer._PATHS.validate_json(allowed, strict=True))
    if not paths:
        raise TaskConflictError("原生返修缺少已核实的写入清单")
    return tuple(sorted(paths))


def run_pilot_quality_loop(
    *,
    developer_run: developer.PilotDeveloperRun,
    checks: Sequence[PilotApprovedCheck],
    authorized: bool,
    tester_available: bool,
    developer_available: bool,
    run_tester: _Tester,
    run_repair: _Repair,
    diagnose_failure: _Diagnose,
    preflight_tester: Callable[[], bool] | None = None,
    sandbox_mailbox: bool = False,
) -> PilotQualityResult:
    """可信宿主接手整轮质量流程，原生回调核实角色、启动、回执来源和实际退出。

    执行器只能返回已核实的原始角色回执。结果不明须抛出 UnconfirmedResultError，
    回读原调用后才能继续。诊断由原宿主对受测版本和实际失败项核实。
    """
    from . import entry
    from .pilot_test_checks import verify_pilot_check_plan

    require_pilot_host()
    if authorized is not True or tester_available is not True or developer_available is not True:
        raise PermissionError("须先核实本轮质量交接授权和两种原生角色可用")
    if (
        not isinstance(developer_run, developer.PilotDeveloperRun)
        or not all(callable(callback) for callback in (run_tester, run_repair, diagnose_failure))
        or (preflight_tester is not None and not callable(preflight_tester))
    ):
        raise ValueError("质量交接须提供原开发调用和可信宿主回调")
    approved_checks = tuple(checks)
    if not approved_checks or not all(
        isinstance(check, PilotApprovedCheck) for check in approved_checks
    ):
        raise ValueError("质量交接须提供原检查清单")
    task_id = developer_run.task_id
    current = developer_run
    with read_task_store() as db:
        if db is None:
            raise TaskConflictError("无法读取原开发调用")
        _ready_development(db, task_id, current.call_id)

    while True:
        snapshot = entry.find_pilot_tester_run(task_id=task_id)
        if snapshot is None:
            if preflight_tester is not None:
                _validate_checks(
                    developer._ROOT,
                    tuple(check.check_id for check in approved_checks),
                    approved_checks,
                )
                with read_task_store() as db:
                    if db is None:
                        raise TaskConflictError("无法读取原开发调用")
                    baseline, reported = _ready_development(db, task_id, current.call_id)
                    _candidate_tree(db, task_id, current.call_id, baseline, reported)
                if preflight_tester() is not True:
                    return PilotQualityResult("preflight_blocked", current, None)
            try:
                snapshot = _test_candidate(
                    current, approved_checks, run_tester, sandbox_mailbox=sandbox_mailbox
                )
            except _UNCERTAIN:
                pending = entry.find_pilot_tester_run(task_id=task_id)
                return PilotQualityResult("unknown", current, pending.run if pending else None)
        test_run = snapshot.run
        if test_run.developer_call_id != current.call_id:
            raise TaskConflictError("测试调用与本次开发交接不一致")
        if snapshot.state in ("claimed", "started"):
            return PilotQualityResult("unknown", current, test_run)
        if snapshot.state == "passed":
            verify_pilot_check_plan(test_run, approved_checks)
            with read_task_store() as db:
                if db is None:
                    raise TaskConflictError("无法读取已通过独测的候选")
                _verify_tested_tree(db, test_run)
            return PilotQualityResult("passed_waiting_review", current, test_run)
        if snapshot.state != "failed":
            status: PilotQualityStatus = "blocked" if snapshot.state == "blocked" else "failed"
            return PilotQualityResult(status, current, test_run)
        if not any(item.outcome == "failed" for item in snapshot.results or ()):
            return PilotQualityResult("failed", current, test_run)

        history = entry.find_pilot_repair_history(task_id=task_id)
        record = next((item for item in history if item.test_run == test_run), None)
        if record is not None and record.state != "approved":
            status = "stopped" if record.state == "stopped" else "unknown"
            return PilotQualityResult(status, current, test_run)
        if record is None and len(history) >= MAX_REPAIR_ROUNDS:
            return PilotQualityResult("exhausted", current, test_run)

        verify_pilot_check_plan(test_run, approved_checks)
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
