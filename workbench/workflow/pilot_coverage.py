"""原宿主核准的同号补测。保留原独测、缺口与审查，不占用代码返修次数。"""

from __future__ import annotations

import sqlite3
import sys
from contextlib import suppress
from typing import TYPE_CHECKING
from uuid import uuid4

from backend.config import get_development_settings
from workbench.logger.llm_log import configure_llm_logging, log_pilot_stage
from workbench.monitor.backend.json_body import parse_unique_json

from . import pilot_developer as developer
from .pilot_codex import is_codex_candidate
from .pilot_developer import PilotDeveloperRun
from .pilot_repair import replace_native_candidate
from .pilot_review import PilotReviewRun, _get_review, _verify_candidate, review_supplements
from .pilot_scenarios import scenario_rows, scenario_targets
from .pilot_submissions import get_pilot_owner, has_recorded_submission, require_pilot_host
from .pilot_supplement import CoverageReview
from .pilot_test_checks import require_pilot_check_manifest
from .pilot_tester import (
    PilotTesterSnapshot,
    _changed_tree_paths,
    _read_progress,
    _read_run,
    _snapshot_candidate,
)
from .task_store import TaskConflictError, lock_task_store, read_store_snapshot, table_exists

if TYPE_CHECKING:
    from .pilot_test_checks import PilotApprovedCheck


def _test_paths(db: sqlite3.Connection, review: PilotReviewRun, reference: str) -> frozenset[str]:
    current = _get_review(db, review.task_id)
    if (
        not current
        or current.run != review
        or current.state != "blocked"
        or not current.block_detail
        or current.block_detail.category != "missing_test"
        or not table_exists(db, "pilot_review_notes")
    ):
        raise TaskConflictError("补测只能接回当前缺覆盖的审查")
    row = db.execute(
        "SELECT payload FROM pilot_review_notes WHERE call_id=? AND reference=?",
        (review.call_id, reference),
    ).fetchone()
    if not row:
        raise TaskConflictError("缺少原宿主核实的补测决定")
    parse_unique_json(row[0])
    note = CoverageReview.model_validate_json(row[0])
    if (
        note.reference != reference
        or {gap.criterion for gap in note.gaps} != set(current.block_detail.criteria)
        or any(gap.action != "change_test" for gap in note.gaps)
    ):
        raise TaskConflictError("补测须逐项明确批准修改测试，不能变更检查清单")
    cases = {(r.criterion, r.origin): r.check_id for r in scenario_rows(db, review.task_id)}
    targets = {
        (a.criterion, a.check_id): a.test.partition("::")[0]
        for target in scenario_targets(db, review.task_id)
        for a in target.checks
    }
    paths = set()
    for gap in note.gaps:
        check = cases.get((gap.criterion, gap.scenario))
        if not check or not (path := targets.get((gap.criterion, check))):
            raise TaskConflictError("缺失场景未绑定获批的测试文件")
        paths.add(path)
    return developer._checked_launch_paths(tuple(paths))


def _reserve_revision(
    review: PilotReviewRun,
    reference: str,
    *,
    authorized: bool,
    execution_stopped: bool,
    direct: bool,
) -> PilotDeveloperRun:
    require_pilot_host()
    if authorized is not True or execution_stopped is not True:
        raise PermissionError("须核实本轮补测授权和原审查退出")
    if not isinstance(review, PilotReviewRun) or not isinstance(reference, str):
        raise ValueError("缺少原审查和补测引用")
    task = review.task_id
    developer.verify_pilot_launch_settings(task, direct=direct)
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        developer.require_pilot_write_access(get_development_settings())
        if direct != is_codex_candidate(db, task):
            raise TaskConflictError("不得改变原补测开发路径")
        _verify_candidate(db, review)
        review_supplements(db, review)
        require_pilot_check_manifest(db, task)
        test = _read_run(db, task)
        if (
            not test
            or not (progress := _read_progress(db, test.run))
            or not test.results
            or progress[1] != test.results
        ):
            raise TaskConflictError("补测缺少原独测与检查预算")
        files = _test_paths(db, review, reference)
        allowed = db.execute(
            "SELECT allowed_paths FROM pilot_developer_runs WHERE task_id=?", (task,)
        ).fetchone()[0]
        if not files <= developer._checked_paths(
            developer._PATHS.validate_json(allowed, strict=True)
        ):
            raise TaskConflictError("补测文件超出原开工写入授权")
        db.execute("""CREATE TABLE IF NOT EXISTS pilot_coverage_revisions (
            task_id TEXT NOT NULL REFERENCES pilot_developer_runs(task_id),
            source_call TEXT PRIMARY KEY,
            review_call TEXT NOT NULL UNIQUE REFERENCES pilot_audit_history(call_id),
            reference TEXT NOT NULL REFERENCES pilot_review_notes(reference),
            original_test TEXT NOT NULL, budget BLOB NOT NULL, files TEXT NOT NULL,
            revision_call TEXT UNIQUE, signed_tree TEXT
        ) STRICT""")
        old = review.developer_call_id
        # 直连仍由原宿主接回，停写送验时才生成新调用。原生先分配新开发调用。
        new = None if direct else uuid4().hex
        if not db.execute(
            "INSERT INTO pilot_coverage_revisions VALUES (?,?,?,?,?,?,?,?,NULL) "
            "ON CONFLICT DO NOTHING",
            (
                task,
                old,
                review.call_id,
                reference,
                test.model_dump_json(),
                progress[0],
                developer._PATHS.dump_json(tuple(sorted(files))).decode(),
                new,
            ),
        ).rowcount:
            raise TaskConflictError("该审查已接回补测，请查原记录")
        run = PilotDeveloperRun(task_id=task, call_id=new or old)
        if new:
            replace_native_candidate(db, test.run, run)
        return run


def claim_coverage_revision(
    review: PilotReviewRun,
    reference: str,
    *,
    authorized: bool,
    execution_stopped: bool,
    role_available: bool,
) -> PilotDeveloperRun:
    """仅认领一次原生开发调用。实际启动和回执沿用开发角色门禁。"""
    if role_available is not True:
        raise PermissionError("须确认原生开发角色可用")
    run = _reserve_revision(
        review, reference, authorized=authorized, execution_stopped=execution_stopped, direct=False
    )
    # 认领事务已提交，计量阶段日志缺失不能让宿主重派或丢失本次调用。
    try:
        configure_llm_logging(get_development_settings().logging)
        log_pilot_stage("pilot.coverage.claimed", request_id=run.task_id)
    except (OSError, RuntimeError, ValueError):
        with suppress(OSError, ValueError):
            print("WARNING | 未确认补测计量阶段日志写入", file=sys.stderr)
    return run


def coverage_origin(db: sqlite3.Connection, task: str, call: str) -> tuple[str, int] | None:
    """沿同号补测归档回到本轮开发。仅供计量，断链或环路不能作为首轮依据。"""
    seen: set[str] = set()
    if table_exists(db, "pilot_coverage_revisions"):
        while row := db.execute(
            "SELECT source_call,original_test FROM pilot_coverage_revisions "
            "WHERE task_id=? AND revision_call=?",
            (task, call),
        ).fetchone():
            if call in seen:
                return None
            seen.add(call)
            call, original = row
            try:
                test = PilotTesterSnapshot.model_validate_json(original)
            except ValueError:
                return None
            if test.state != "passed" or (test.run.task_id, test.run.developer_call_id) != (
                task,
                call,
            ):
                return None
    return call, len(seen)


def return_coverage_candidate(
    run: PilotDeveloperRun,
    review: PilotReviewRun,
    reference: str,
    *,
    authorized: bool,
    execution_stopped: bool,
) -> None:
    if (run.task_id, run.call_id) != (review.task_id, review.developer_call_id):
        raise TaskConflictError("补测必须对应原直连开发调用")
    _reserve_revision(
        review, reference, authorized=authorized, execution_stopped=execution_stopped, direct=True
    )


def find_coverage_test(review: PilotReviewRun) -> PilotTesterSnapshot | None:
    """按原审查回查接回前已签收的独测，不替代本轮验收。"""
    require_pilot_host()
    with read_store_snapshot() as db:
        if not db or not has_recorded_submission(db, review.task_id, get_pilot_owner()):
            raise PermissionError("无法核实原补测宿主")
        original = _get_review(db, review.task_id, call_id=review.call_id)
        if not original or original.run != review:
            raise TaskConflictError("补测与原审查不符")
        if not table_exists(db, "pilot_coverage_revisions"):
            return None
        row = db.execute(
            "SELECT original_test FROM pilot_coverage_revisions WHERE task_id=? AND review_call=?",
            (review.task_id, review.call_id),
        ).fetchone()
        if not row:
            return None
        test = PilotTesterSnapshot.model_validate_json(row[0])
        if (
            test.state != "passed"
            or test.run.task_id != review.task_id
            or test.run.developer_call_id != review.developer_call_id
            or test.run.call_id != review.test_call_id
            or test.run.candidate_tree != review.candidate_tree
        ):
            raise TaskConflictError("归档独测与补测来源不符")
        return test


def pending_coverage(db: sqlite3.Connection, task: str, call: str | None) -> bool:
    return bool(
        call
        and table_exists(db, "pilot_coverage_revisions")
        and db.execute(
            "SELECT 1 FROM pilot_coverage_revisions "
            "WHERE task_id=? AND source_call=? AND revision_call IS NULL",
            (task, call),
        ).fetchone()
    )


def _pending_files(
    db: sqlite3.Connection,
    run: PilotDeveloperRun,
    *,
    previous: str | None = None,
) -> tuple[str, frozenset[str]] | None:
    if not table_exists(db, "pilot_coverage_revisions"):
        return None
    row = db.execute(
        "SELECT review_call,reference,files FROM pilot_coverage_revisions "
        "WHERE task_id=? AND signed_tree IS NULL AND (revision_call=? OR "
        "(revision_call IS NULL AND source_call=?))",
        (run.task_id, run.call_id, previous),
    ).fetchone()
    if not row:
        return None
    original = _get_review(db, run.task_id, call_id=row[0])
    if not original:
        raise TaskConflictError("补测原审查不存在")
    files = _test_paths(db, original.run, row[1])
    if files != frozenset(developer._PATHS.validate_json(row[2], strict=True)):
        raise TaskConflictError("补测授权范围发生变化")
    return original.run.candidate_tree, files


def coverage_launch_paths(
    db: sqlite3.Connection,
    run: PilotDeveloperRun,
    baseline: str,
    allowed: frozenset[str],
) -> frozenset[str]:
    pending = _pending_files(db, run)
    if not pending:
        return allowed
    tree, files = pending
    if not files <= allowed or _snapshot_candidate(baseline, allowed_paths=allowed)[0] != tree:
        raise TaskConflictError("补测启动前原候选或核准范围变化")
    return files


def verify_coverage_report_paths(
    db: sqlite3.Connection, run: PilotDeveloperRun, changed: frozenset[str]
) -> None:
    """未完成补测时可以只报告部分文件，但不能扩大到原开发范围。"""
    if (pending := _pending_files(db, run)) and not changed <= pending[1]:
        raise TaskConflictError("开发回执包含本轮补测范围外的文件")


def sign_coverage_revision(
    db: sqlite3.Connection,
    run: PilotDeveloperRun,
    baseline: str,
    allowed: frozenset[str],
    *,
    previous: str | None = None,
    changed: frozenset[str] | None = None,
    investigation: object | None,
) -> tuple[str, frozenset[str]] | None:
    pending = _pending_files(db, run, previous=previous)
    if not pending:
        return None
    original, files = pending
    tree, paths = _snapshot_candidate(baseline, allowed_paths=allowed)
    if (
        investigation is not None
        or not files <= allowed
        or changed is not None
        and changed != files
        or _changed_tree_paths(original, tree) != files
        or not all((developer._ROOT / path).is_file() for path in files)
        or db.execute(
            "SELECT 1 FROM pilot_audit_history WHERE task_id=? AND candidate_tree=?",
            (run.task_id, tree),
        ).fetchone()
    ):
        raise TaskConflictError("须在原候选上仅更新核准的补测文件，不能沿用旧树或缺陷凭据")
    if not db.execute(
        "UPDATE pilot_coverage_revisions SET revision_call=?,signed_tree=? "
        "WHERE task_id=? AND signed_tree IS NULL AND (revision_call=? OR "
        "(revision_call IS NULL AND source_call=?))",
        (run.call_id, tree, run.task_id, run.call_id, previous),
    ).rowcount:
        raise TaskConflictError("补测调用已变化")
    return tree, paths


def verify_coverage_candidate(
    db: sqlite3.Connection,
    run: PilotDeveloperRun,
    tree: str,
    checks: tuple[PilotApprovedCheck, ...],
) -> None:
    from .pilot_test_checks import _retry_budget_digest

    if table_exists(db, "pilot_coverage_revisions"):
        row = db.execute(
            "SELECT signed_tree,budget FROM pilot_coverage_revisions "
            "WHERE task_id=? AND revision_call=?",
            (run.task_id, run.call_id),
        ).fetchone()
        if row and row != (tree, _retry_budget_digest(checks)):
            raise TaskConflictError("补测须按签收的新树、原完整清单和预算独立重测")
