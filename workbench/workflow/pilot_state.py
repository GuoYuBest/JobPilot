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
from .pilot_mixed_repair import read_mixed_repair
from .pilot_repair import _has_repair_column, _has_repairs, claimed_mixed_repair
from .pilot_review import _RECOVERY_STEPS, PilotReviewSnapshot, _get_review
from .pilot_submissions import get_pilot_owner, has_recorded_submission, require_pilot_host
from .pilot_tester import (
    _RESULTS,
    PilotTesterSnapshot,
    _candidate_tree,
    _read_pilot_test_retry,
    _read_progress,
    _read_run,
    _ready_development,
    describe_test_block,
)
from .task_store import TaskConflictError, lock_task_store, read_store_snapshot, table_exists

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
    preflight_failures: tuple[str, ...] = ()


class _Preflight(NamedTuple):
    tree: str
    manifest: bytes
    budget: bytes
    reason: str | None
    bound: int


def _read_preflight(db: sqlite3.Connection, run: PilotDeveloperRun) -> _Preflight | None:
    if not table_exists(db, "pilot_preflight"):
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
    """正式认领事务还须核对同一候选的预检通过证据，拒绝绕过图手工抢占。"""
    from .pilot_quality import is_claiming_candidate

    saved = validate_preflight(db, run, tree, checks)
    if is_codex_candidate(db, run.task_id) and (
        not is_claiming_candidate(run) or not saved or not saved.bound or saved.reason is not None
    ):
        raise TaskConflictError("直连独测须由验收图在预检通过后认领")


def validate_preflight(
    db: sqlite3.Connection,
    run: PilotDeveloperRun,
    tree: str,
    checks: tuple[PilotApprovedCheck, ...],
    *,
    recording_block: bool = False,
) -> _Preflight | None:
    """预检已通过但尚未认领时，恢复和并发认领须保留获批范围与时限。"""
    from .pilot_coverage import verify_coverage_candidate
    from .pilot_test_checks import _retry_budget_digest

    verify_coverage_candidate(db, run, tree, checks)
    mixed = claimed_mixed_repair(db, run.task_id, run.call_id)
    if mixed and mixed[1].budget_digest != _retry_budget_digest(checks).hex():
        raise TaskConflictError("混合返修须按原完整检查清单和时限复验")
    if (
        not recording_block
        and is_codex_candidate(db, run.task_id)
        and db.execute(
            "SELECT 1 FROM pilot_codex_candidates WHERE task_id=? AND call_id=? "
            "AND preflight IS NOT NULL",
            (run.task_id, run.call_id),
        ).fetchone()
    ):
        raise TaskConflictError("直连候选已确认前置检查失败，须修订后重新送验")
    saved = _read_preflight(db, run)
    if (
        saved
        and saved.bound
        and (tree != saved.tree or _retry_budget_digest(checks) != saved.budget)
    ):
        raise TaskConflictError("候选、清单或预算与已通过的预检不一致")
    return saved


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
        validate_preflight(db, run, tree, checks, recording_block=reason is not None)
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
    with read_store_snapshot() as db:
        if db is None:
            raise PermissionError("无法核实工作流原宿主")
        yield db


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
    db: sqlite3.Connection,
    test: PilotTesterSnapshot,
    direct: bool,
    round_number: int,
    mixed: PilotReviewSnapshot | None = None,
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
        if mixed and not _has_repair_column(db, "mixed"):
            return None
        fields = ",audit_call_id,mixed" if mixed else ""
        row = db.execute(
            f"SELECT state,round_number{fields} FROM pilot_repair_runs WHERE task_id=? "
            "AND developer_call_id=? AND test_call_id=? AND candidate_tree=?",
            (run.task_id, run.developer_call_id, run.call_id, run.candidate_tree),
        ).fetchone()
        if row:
            match row[0]:
                case "reserved":
                    return "decision_pending", "verify_original_call", row[1]
                case "approved":
                    if mixed and (
                        row[2] != mixed.run.call_id
                        or not (saved := read_mixed_repair(row[3]))
                        or not saved.has_pins
                        or saved.verification.detail != mixed.block_detail
                        or _get_review(db, run.task_id) != mixed
                    ):
                        return None
                    return "repair_approved", "claim_approved_repair", row[1]
                case "stopped":
                    return "repair_stopped", None, row[1]
    return None


def read_pilot_state(run: PilotDeveloperRun, *, recorded_only: bool = False) -> PilotState:
    """只读查询原宿主当前开发调用。未签收的进度不得推进至审查。"""
    require_pilot_host()
    owner = get_pilot_owner()
    with _read_snapshot() as db:
        if not has_recorded_submission(db, run.task_id, owner):
            raise PermissionError("无法核实工作流原宿主")
        return _read_state(db, run, recorded_only=recorded_only)


def _read_state(
    db: sqlite3.Connection, run: PilotDeveloperRun, *, recorded_only: bool
) -> PilotState:
    """同一事务读取。只读投影不建树，已有宿主授权的执行前核验才可检查工作区。"""
    from .pilot_test_checks import _stored_check_manifest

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
    failures: tuple[str, ...] = ()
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
    elif direct and status == "ready":
        candidate = db.execute(
            "SELECT c.tree,c.preflight FROM pilot_codex_candidates c JOIN pilot_tester_runs t "
            "ON c.call_id=t.developer_call_id AND c.task_id=t.task_id "
            "WHERE c.task_id=? AND c.call_id=? AND t.state='required'",
            (run.task_id, run.call_id),
        ).fetchone()
        if not candidate:
            raise TaskConflictError("缺少原直连送验版本")
        # 已确认断言失败后允许修订，回查只能读取原树。
        if recorded_only or candidate[1] is not None:
            tree = candidate[0]
        if candidate[1] is not None:
            results = _RESULTS.validate_json(candidate[1], strict=True)
            failures = tuple(item.check_id for item in results if item.outcome == "failed")
            if not failures:
                raise TaskConflictError("缺少已确认失败的预检项")
    if tree is None and status == "ready" and not recorded_only:
        _, reported = _ready_development(db, run.task_id, run.call_id)
        tree = _candidate_tree(db, run.task_id, run.call_id, baseline, reported)
    phase, reason, recovery = _next_step(status, test, review, rounds, retry is not None)
    if direct and phase == "review" and review and review.state == "blocked":
        from .pilot_coverage import pending_coverage

        if pending_coverage(db, run.task_id, run.call_id):
            reason, recovery = "coverage_returned", "submit_new_candidate"
    mixed = (
        not direct
        and phase == "review"
        and review
        and review.block_detail
        and review.block_detail.category == "mixed"
    )
    if (
        (phase == "repair" or mixed)
        and test
        and (decision := _repair_step(db, test, direct, rounds, review if mixed else None))
    ):
        phase = "repair"
        reason, recovery, rounds = decision
    budget = saved[0] if saved else None
    if phase == "preflight" and (checkpoint := _read_preflight(db, run)):
        if recorded_only and tree is None:
            tree = checkpoint.tree
        if checkpoint.tree == tree:
            manifest = (checkpoint.manifest,)
            budget, reason = checkpoint.budget, checkpoint.reason
            recovery = "verify_preflight" if reason else "recheck_before_claim"
        elif checkpoint.bound:
            reason, recovery = "candidate_changed", "verify_original_call"
    if failures:
        phase, reason, recovery = "repair", describe_test_block(results), "submit_new_candidate"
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
        preflight_failures=failures,
    )


@dataclass(frozen=True, slots=True)
class PilotStage:
    """研发图及监测共用的已记录阶段，不授予查看原文或执行权限。"""

    phase: str
    run: PilotDeveloperRun | None = None
    state: PilotState | None = None
    commit_id: str | None = None


def read_recorded_stage(
    db: sqlite3.Connection, task_id: str, planning_status: str, *, direct_only: bool = False
) -> PilotStage:
    from .pilot_submissions import read_planning_step

    if planning_status != "decision_recorded":
        return PilotStage(planning_status)
    row = (
        db.execute(
            "SELECT state, call_id, commit_id FROM pilot_developer_runs WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if _has_runs(db)
        else None
    )
    if not row:
        return PilotStage(read_planning_step(db, task_id) or "unconfirmed")
    status, call_id, commit_id = row
    if not call_id:
        return PilotStage("developing" if status == "direct" else status)
    if direct_only and not is_codex_candidate(db, task_id):
        raise TaskConflictError("直连研发图不能接手原生开发调用")
    run = PilotDeveloperRun(task_id=task_id, call_id=call_id)
    if status != "ready":
        return PilotStage(status, run, commit_id=commit_id)
    state = _read_state(db, run, recorded_only=True)
    phase = "revising" if state.recovery == "submit_new_candidate" else state.phase
    return PilotStage(phase, run, state)
