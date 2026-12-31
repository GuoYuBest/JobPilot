"""直连送验及返修。"""

import sqlite3
from uuid import uuid4

from pydantic import BaseModel, ConfigDict

from backend.config import get_development_settings
from workbench.agents.pilot import PilotDecision
from workbench.agents.pilot_developer import PilotRunId
from workbench.agents.pilot_investigation import PilotInvestigation
from workbench.logger import configure_llm_logging
from workbench.logger.llm_log import log_pilot_stage

from . import pilot_developer as developer
from .intent.work_plan import MAX_REPAIR_ROUNDS
from .pilot_acceptance import acceptance_evidence, save_acceptance
from .pilot_submissions import get_pilot_owner, has_recorded_submission, require_pilot_host
from .pilot_tester import PilotTesterRun
from .task_store import TaskConflictError, lock_task_store, read_task_store, table_exists
from .workspace_write import reserve_workspace_writer, workspace_scope


def is_codex_candidate(db: sqlite3.Connection, task_id: str) -> bool:
    return bool(
        table_exists(db, "pilot_codex_candidates")
        and db.execute(
            "SELECT 1 FROM pilot_codex_candidates WHERE task_id=?", (task_id,)
        ).fetchone()
    )


def verify_codex_tree(db: sqlite3.Connection, task_id: str, call_id: str, tree: str) -> None:
    from .pilot_coverage import pending_coverage

    if is_codex_candidate(db, task_id) and (
        pending_coverage(db, task_id, call_id)
        or not db.execute(
            "SELECT 1 FROM pilot_codex_candidates WHERE task_id=? AND call_id=? "
            "AND tree=? AND returned IS NULL",
            (task_id, call_id, tree),
        ).fetchone()
    ):
        raise TaskConflictError("与 Codex 送验候选不一致或已退回")


def submit_codex_candidate(
    *,
    decision: PilotDecision,
    manager_report: str,
    handoff: developer.PilotDevelopmentHandoff,
    authorized: bool,
    execution_stopped: bool,
    expected_call_id: str | None = None,
    investigation: PilotInvestigation | None = None,
) -> developer.PilotDeveloperRun:
    """原宿主停写后同号送验。仅首次可省略调用号，修订必须绑定刚退回的调用。"""
    from .pilot_coverage import pending_coverage, sign_coverage_revision
    from .pilot_investigation import sign_codex_investigation
    from .pilot_scenarios import verify_scenarios
    from .pilot_tester import _snapshot_candidate, require_pilot_tester

    require_pilot_host()
    manager = developer.parse_pilot_developer_plan(manager_report)
    handoff = developer._verify_handoff(decision, manager, handoff)
    task_id = handoff.task_id
    owner = get_pilot_owner()
    with developer.launch_check(task_id, "permission"):
        if authorized is not True or execution_stopped is not True or decision.action != "finish":
            raise PermissionError("须核对复核、授权与停写")
    developer.verify_pilot_launch_settings(task_id, direct=True)
    configure_llm_logging(get_development_settings().logging)
    run = developer.PilotDeveloperRun(task_id=task_id, call_id=uuid4().hex)
    scope = workspace_scope(developer._ROOT)
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        if not has_recorded_submission(db, task_id, owner) or not developer._has_runs(db):
            raise PermissionError("无法核实原 Codex 宿主")
        row = db.execute(
            "SELECT state,call_id,baseline_commit,allowed_paths FROM pilot_developer_runs "
            "WHERE task_id=? AND decision_digest=? AND manager_digest=?",
            (task_id, developer._digest(decision), developer._digest(manager)),
        ).fetchone()
        with developer.launch_check(task_id, "permission"):
            developer.require_pilot_write_access(get_development_settings())
            if row is None:
                raise TaskConflictError("送验与原规划不符")
            if expected_call_id != row[1]:
                raise TaskConflictError("送验前原开发调用已变化")
        with developer.launch_check(task_id, "baseline"):
            verify_scenarios(db, task_id, handoff.matrix)
            if row[2] != handoff.baseline_commit:
                raise TaskConflictError("与开工基线不符")
            developer._verify_handoff_head(handoff.baseline_commit)
        with developer.launch_check(task_id, "paths"):
            if row[3] != developer._PATHS.dump_json(handoff.allowed_paths).decode():
                raise TaskConflictError("送验与原规划或开工范围不符")
            allowed = developer._checked_launch_paths(handoff.allowed_paths)
        db.execute("""CREATE TABLE IF NOT EXISTS pilot_codex_candidates (
            task_id TEXT NOT NULL REFERENCES pilot_developer_runs(task_id),
            call_id TEXT PRIMARY KEY, tree TEXT NOT NULL, returned TEXT, preflight TEXT,
            UNIQUE(task_id,tree)
        ) STRICT""")
        coverage = pending_coverage(db, task_id, expected_call_id)
        if row[:2] == ("direct", None):
            with developer.launch_check(task_id, "workspace"):
                reserve_workspace_writer(db, scope, task_id)
        elif row[0] == "ready" and (
            coverage
            or db.execute(
                "SELECT 1 FROM pilot_codex_candidates WHERE task_id=? AND call_id=? "
                "AND (returned IS NOT NULL OR (preflight IS NOT NULL AND EXISTS ("
                "SELECT 1 FROM pilot_tester_runs WHERE developer_call_id=? AND state='required')))",
                (task_id, row[1], row[1]),
            ).fetchone()
        ):
            developer._require_developer_stage(
                db,
                developer.PilotDeveloperRun(task_id=task_id, call_id=row[1]),
                owner,
                scope,
                ("ready",),
            )
            db.execute(
                "DELETE FROM pilot_tester_runs WHERE task_id=? AND developer_call_id=?",
                (task_id, row[1]),
            )
        else:
            raise TaskConflictError("只允许原 Codex 首次送验或已退回的返修")
        with developer.launch_check(task_id, "paths"):
            if coverage:
                signed = sign_coverage_revision(
                    db,
                    run,
                    handoff.baseline_commit,
                    allowed,
                    previous=expected_call_id,
                    investigation=investigation,
                )
                if signed is None:
                    raise TaskConflictError("缺少补测接回记录")
                tree, paths = signed
            else:
                tree, paths = _snapshot_candidate(handoff.baseline_commit, allowed_paths=allowed)
        if not db.execute(
            "INSERT OR IGNORE INTO pilot_codex_candidates(task_id,call_id,tree) VALUES (?,?,?)",
            (task_id, run.call_id, tree),
        ).rowcount:
            raise TaskConflictError("同候选不可重复送验")
        save_acceptance(db, task_id, handoff.acceptance)
        db.execute(
            "UPDATE pilot_developer_runs SET state='ready',call_id=?,reported_paths=? "
            "WHERE task_id=?",
            (run.call_id, developer._PATHS.dump_json(tuple(sorted(paths))).decode(), task_id),
        )
        if not coverage:
            sign_codex_investigation(
                db, task_id, expected_call_id, run.call_id, tree, investigation
            )
        require_pilot_tester(db, run)
    log_pilot_stage("pilot.codex.ready", request_id=task_id)
    return run


def count_codex_repairs(db: sqlite3.Connection, task_id: str, call_id: str) -> int:
    return int(
        db.execute(
            "SELECT count(*) FROM pilot_codex_candidates WHERE task_id=? AND returned IS NOT NULL "
            "AND rowid < (SELECT rowid FROM pilot_codex_candidates WHERE task_id=? AND call_id=?)",
            (task_id, task_id, call_id),
        ).fetchone()[0]
    )


class ManualRepairApproval(BaseModel):
    """原桌面宿主对本次明确人工决定的记录，仅限所列失败候选。"""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        hide_input_in_errors=True,
        revalidate_instances="always",
    )
    approval_id: PilotRunId
    confirmed: bool
    test: PilotTesterRun
    review_call_id: PilotRunId | None


def find_manual_repair(run: developer.PilotDeveloperRun) -> ManualRepairApproval | None:
    require_pilot_host()
    with read_task_store() as db:
        if db is None or not has_recorded_submission(db, run.task_id, get_pilot_owner()):
            raise PermissionError("无法核实原 Codex 宿主")
        if not table_exists(db, "pilot_manual_repairs"):
            return None
        row = db.execute(
            "SELECT receipt FROM pilot_manual_repairs WHERE task_id=? AND call_id=?",
            (run.task_id, run.call_id),
        ).fetchone()
        return ManualRepairApproval.model_validate_json(row[0]) if row else None


def return_codex_candidate(
    *,
    run: developer.PilotDeveloperRun,
    authorized: bool,
    execution_stopped: bool,
    manual: ManualRepairApproval | None = None,
) -> None:
    """确认缺陷，保留占用与历史。"""
    from .pilot_review import _get_review, require_pilot_audit_defect
    from .pilot_test_checks import require_pilot_check_manifest
    from .pilot_tester import _candidate_tree, _read_run, _ready_development

    require_pilot_host()
    if execution_stopped is not True:
        raise PermissionError("返修须确认原调用已停止")
    # 锁外权限和档位检查也会留下受阻事件，先排除错号和已退回的调用。
    with read_task_store() as read:
        if read is None or not has_recorded_submission(read, run.task_id, get_pilot_owner()):
            raise PermissionError("无法核实原 Codex 宿主")
        pending = (
            is_codex_candidate(read, run.task_id)
            and read.execute(
                "SELECT 1 FROM pilot_codex_candidates c JOIN pilot_developer_runs d "
                "ON d.task_id=c.task_id AND d.call_id=c.call_id "
                "WHERE c.task_id=? AND c.call_id=? AND c.returned IS NULL AND d.state='ready'",
                (run.task_id, run.call_id),
            ).fetchone()
        )
        if not pending:
            if authorized is not True:
                raise PermissionError("无法核实原开发调用")
            raise TaskConflictError("无法核实当前待退回的 Codex 候选")
    with developer.launch_check(run.task_id, "permission"):
        if authorized is not True:
            raise PermissionError("须核实本轮返修授权")
    developer.verify_pilot_launch_settings(run.task_id, direct=True)
    configure_llm_logging(get_development_settings().logging)
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        baseline, reported = _ready_development(db, run.task_id, run.call_id)
        with developer.launch_check(run.task_id, "permission"):
            developer.require_pilot_write_access(get_development_settings())
        test = _read_run(db, run.task_id)
        if (
            not is_codex_candidate(db, run.task_id)
            or test is None
            or test.run.developer_call_id != run.call_id
            or test.run.candidate_tree
            != _candidate_tree(db, run.task_id, run.call_id, baseline, reported)
        ):
            raise TaskConflictError("无法核实原 Codex 送验及独测候选")
        review = _get_review(db, run.task_id, test_call_id=test.run.call_id)
        failed = test.state == "failed" and any(
            item.outcome == "failed" for item in test.results or ()
        )
        if test.state == "passed" and review is not None:
            require_pilot_audit_defect(db, test.run, review.run)
        elif not failed:
            raise TaskConflictError("不能把未知、受阻或缺少定位的结果当作返修")
        require_pilot_check_manifest(db, run.task_id)
        exhausted = count_codex_repairs(db, run.task_id, run.call_id) >= MAX_REPAIR_ROUNDS
        if manual is None:
            if exhausted:
                with developer.launch_check(run.task_id, "permission"):
                    raise TaskConflictError("已达到同号返修上限，须核实本次人工授权")
        else:
            with developer.launch_check(run.task_id, "permission"):
                if not isinstance(manual, ManualRepairApproval) or manual.confirmed is not True:
                    raise PermissionError("须核实本次人工授权")
                manual = ManualRepairApproval.model_validate(manual)
            if (
                not exhausted
                or manual.test != test.run
                or manual.review_call_id != (review.run.call_id if review else None)
                or not acceptance_evidence(db, test.run)
            ):
                raise TaskConflictError("与本轮耗尽的候选或缺陷回执不符")
            db.execute("""CREATE TABLE IF NOT EXISTS pilot_manual_repairs (
                call_id TEXT PRIMARY KEY REFERENCES pilot_codex_candidates(call_id),
                task_id TEXT NOT NULL REFERENCES pilot_developer_runs(task_id),
                approval_id TEXT NOT NULL UNIQUE, receipt TEXT NOT NULL,
                granted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            ) STRICT""")
            if not db.execute(
                "INSERT INTO pilot_manual_repairs(call_id,task_id,approval_id,receipt) "
                "VALUES (?,?,?,?) ON CONFLICT DO NOTHING",
                (run.call_id, run.task_id, manual.approval_id, manual.model_dump_json()),
            ).rowcount:
                raise TaskConflictError("本次人工授权已使用")
        if not db.execute(
            "UPDATE pilot_codex_candidates SET returned=? WHERE call_id=? AND returned IS NULL",
            (test.model_dump_json(), run.call_id),
        ).rowcount:
            raise TaskConflictError("候选已退回")
    event = "pilot.codex.manual.started" if manual else "pilot.codex.repair.started"
    log_pilot_stage(event, request_id=run.task_id)
