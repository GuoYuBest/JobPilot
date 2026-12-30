"""从原任务的开发、独测及审查凭据读取当前验收状态，不授予执行权限。"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, NamedTuple

from workbench.agents.pilot_tester import PilotTestResult

from .intent.work_plan import MAX_REPAIR_ROUNDS
from .pilot_codex import count_codex_repairs, is_codex_candidate
from .pilot_developer import PilotDeveloperRun, _has_runs
from .pilot_repair import _has_repairs
from .pilot_review import _RECOVERY_STEPS, PilotReviewSnapshot, _get_review
from .pilot_submissions import get_pilot_owner, has_recorded_submission, require_pilot_host
from .pilot_tester import (
    PilotTesterSnapshot,
    _candidate_tree,
    _read_pilot_test_retry,
    _read_progress,
    _read_run,
    _ready_development,
    describe_test_block,
)
from .task_store import TaskConflictError, lock_task_store, read_task_store

if TYPE_CHECKING:
    from .pilot_test_checks import PilotApprovedCheck

type PilotPhase = Literal["developer", "preflight", "tester", "review", "repair", "delivery"]


@dataclass(frozen=True, slots=True)
class PilotState:
    """进度仅供核对。只有 test.results 和 review.state 表示角色的签收结果。"""

    developer_run: PilotDeveloperRun
    developer_status: str
    baseline_commit: str
    candidate_tree: str | None
    is_direct: bool
    repair_round: int
    check_manifest: str | None
    budget_digest: str | None
    test: PilotTesterSnapshot | None
    progress: tuple[PilotTestResult, ...]
    retry_of: str | None
    review: PilotReviewSnapshot | None
    phase: PilotPhase
    reason: str | None
    recovery: str | None


class _Preflight(NamedTuple):
    tree: str
    manifest: bytes
    budget: bytes
    reason: str | None
    bound: int


def _read_preflight(db: sqlite3.Connection, run: PilotDeveloperRun) -> _Preflight | None:
    if not db.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='pilot_preflight'"
    ).fetchone():
        return None
    row = db.execute(
        "SELECT candidate_tree,manifest,budget,reason,bound FROM pilot_preflight "
        "WHERE task_id=? AND developer_call_id=?",
        (run.task_id, run.call_id),
    ).fetchone()
    return _Preflight(*row) if row else None


def verify_preflight_checkpoint(
    db: sqlite3.Connection,
    run: PilotDeveloperRun,
    tree: str,
    checks: tuple[PilotApprovedCheck, ...],
) -> None:
    """预检已通过但尚未认领时，恢复和并发认领须保留获批范围与时限。"""
    from .pilot_test_checks import _retry_budget_digest

    saved = _read_preflight(db, run)
    if (
        saved
        and saved.bound
        and (tree != saved.tree or _retry_budget_digest(checks) != saved.budget)
    ):
        raise TaskConflictError("候选、清单或预算与已通过的预检不一致")


def save_preflight(
    run: PilotDeveloperRun,
    tree: str,
    checks: tuple[PilotApprovedCheck, ...],
    reason: str | None,
) -> None:
    """只记录认领前边界，不能作为执行凭据。独测认领后由原角色表接管。"""
    from .pilot_test_checks import (
        _check_manifest,
        _retry_budget_digest,
        verify_preflight_check_plan,
    )

    require_pilot_host()
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        _ready_development(db, run.task_id, run.call_id)
        if _read_run(db, run.task_id) is not None:
            raise TaskConflictError("已认领独测，不能覆盖预检记录")
        verify_preflight_check_plan(db, run.task_id, checks)
        verify_preflight_checkpoint(db, run, tree, checks)
        db.execute("""CREATE TABLE IF NOT EXISTS pilot_preflight (
            task_id TEXT NOT NULL REFERENCES pilot_submissions(task_id),
            developer_call_id TEXT PRIMARY KEY,
            candidate_tree TEXT NOT NULL, manifest BLOB NOT NULL, budget BLOB NOT NULL,
            reason TEXT, bound INTEGER NOT NULL CHECK(bound IN (0,1))
        ) STRICT""")
        db.execute(
            "INSERT INTO pilot_preflight VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(developer_call_id) DO UPDATE SET candidate_tree=excluded.candidate_tree, "
            "manifest=excluded.manifest, budget=excluded.budget, reason=excluded.reason, "
            "bound=max(bound,excluded.bound)",
            (
                run.task_id,
                run.call_id,
                tree,
                _check_manifest(checks),
                _retry_budget_digest(checks),
                reason,
                reason is None,
            ),
        )


@contextmanager
def _read_snapshot() -> Iterator[sqlite3.Connection]:
    """跨表读取时固定同一快照，保留外层已有事务。"""
    with read_task_store() as db:
        if db is None:
            raise PermissionError("无法核实工作流原宿主")
        if db.in_transaction:
            yield db
            return
        db.execute("BEGIN")
        try:
            yield db
        finally:
            db.rollback()


def _next_step(
    status: str,
    test: PilotTesterSnapshot | None,
    review: PilotReviewSnapshot | None,
    round_number: int,
    retried: bool,
) -> tuple[PilotPhase, str | None, str | None]:
    if status == "completed":
        return "delivery", None, None
    if status != "ready":
        return "developer", status, "verify_developer_receipt"
    if test is None:
        return "preflight", None, None
    if test.state in ("claimed", "started"):
        return "tester", "unknown", "verify_original_call"
    if test.state == "blocked":
        reason = describe_test_block(test.results or (), expected=len(test.run.check_ids))
        if retried or {"mixed", "limit", "evidence"}.intersection(reason.split(".")):
            return "tester", reason, "manual_check"
        return "tester", reason, "verify_recovery_and_budget"
    if test.state == "failed" and not any(item.outcome == "failed" for item in test.results or ()):
        return "tester", "evidence", "manual_check"
    if review and review.state == "defects" and review.defect is None:
        return "review", "review_defects", "manual_check"
    if test.state == "failed" or (review and review.state == "defects"):
        cause = "test_failed" if test.state == "failed" else "review_defects"
        return (
            "repair",
            cause,
            "manual_approval" if round_number >= MAX_REPAIR_ROUNDS else "verify_defect",
        )
    if test.state != "passed":
        return "tester", test.state, "verify_original_call"
    if not review:
        return "review", None, None
    if review.state == "passed":
        return "delivery", None, "verify_commit"
    if review.state == "blocked":
        step = _RECOVERY_STEPS.get(review.block_reason or "", "manual_check")
        return (
            "review",
            review.block_reason or "blocked",
            "manual_check" if review.retry_of else step,
        )
    return "review", "unknown", "verify_original_call"


def _repair_step(
    db: sqlite3.Connection, test: PilotTesterSnapshot, direct: bool, round_number: int
) -> tuple[str, str | None, int] | None:
    run = test.run
    if direct:
        if db.execute(
            "SELECT 1 FROM pilot_codex_candidates WHERE task_id=? AND call_id=? "
            "AND tree=? AND returned IS NOT NULL",
            (run.task_id, run.developer_call_id, run.candidate_tree),
        ).fetchone():
            return "codex_returned", "submit_new_candidate", round_number + 1
    elif _has_repairs(db):
        row = db.execute(
            "SELECT state,round_number FROM pilot_repair_runs WHERE task_id=? "
            "AND developer_call_id=? AND test_call_id=? AND candidate_tree=?",
            (run.task_id, run.developer_call_id, run.call_id, run.candidate_tree),
        ).fetchone()
        if row:
            match row[0]:
                case "reserved":
                    return "decision_pending", "verify_original_call", row[1]
                case "approved":
                    return "repair_approved", "claim_approved_repair", row[1]
                case "stopped":
                    return "repair_stopped", None, row[1]
    return None


def read_pilot_state(run: PilotDeveloperRun) -> PilotState:
    """只读查询原宿主当前开发调用。未签收的进度不得推进至审查。"""
    from .pilot_test_checks import _stored_check_manifest

    require_pilot_host()
    owner = get_pilot_owner()
    with _read_snapshot() as db:
        if not has_recorded_submission(db, run.task_id, owner):
            raise PermissionError("无法核实工作流原宿主")
        if not _has_runs(db):
            raise TaskConflictError("缺少原开发记录")
        row = db.execute(
            "SELECT state, baseline_commit FROM pilot_developer_runs WHERE task_id=? AND call_id=?",
            (run.task_id, run.call_id),
        ).fetchone()
        if not row:
            raise TaskConflictError("当前开发调用与验收请求不符")
        status, baseline = row
        direct = is_codex_candidate(db, run.task_id)
        rounds = 0
        if direct:
            rounds = count_codex_repairs(db, run.task_id, run.call_id)
        elif _has_repairs(db):
            rounds = db.execute(
                "SELECT count(*) FROM pilot_repair_runs WHERE task_id=? AND state='claimed'",
                (run.task_id,),
            ).fetchone()[0]
        test = _read_run(db, run.task_id)
        manifest = _stored_check_manifest(db, run.task_id)
        review = None
        saved = None
        retry = None
        tree = None
        if test:
            if test.run.developer_call_id != run.call_id:
                raise TaskConflictError("独测调用与开发调用不符")
            tree = test.run.candidate_tree
            saved = _read_progress(db, test.run)
            retry = _read_pilot_test_retry(db, test.run)
            review = _get_review(db, run.task_id, test_call_id=test.run.call_id)
            if review and (
                test.state != "passed"
                or review.run.developer_call_id != run.call_id
                or review.run.candidate_tree != tree
            ):
                raise TaskConflictError("审查缺少同版本独测凭据")
        elif status == "ready":
            _, reported = _ready_development(db, run.task_id, run.call_id)
            tree = _candidate_tree(db, run.task_id, run.call_id, baseline, reported)
        phase, reason, recovery = _next_step(status, test, review, rounds, retry is not None)
        if phase == "repair" and test and (decision := _repair_step(db, test, direct, rounds)):
            reason, recovery, rounds = decision
        budget = saved[0] if saved else None
        if phase == "preflight" and (checkpoint := _read_preflight(db, run)):
            if checkpoint.tree == tree:
                manifest = (checkpoint.manifest,)
                budget, reason = checkpoint.budget, checkpoint.reason
                recovery = "verify_preflight" if reason else "recheck_before_claim"
            elif checkpoint.bound:
                reason, recovery = "candidate_changed", "verify_original_call"
        return PilotState(
            developer_run=run,
            developer_status=status,
            baseline_commit=baseline,
            candidate_tree=tree,
            is_direct=direct,
            repair_round=rounds,
            check_manifest=manifest[0].hex() if manifest else None,
            budget_digest=budget.hex() if budget else None,
            test=test,
            progress=(saved[1] or ()) if saved else (),
            retry_of=retry[0].run.call_id if retry else None,
            review=review,
            phase=phase,
            reason=reason,
            recovery=recovery,
        )
