"""保存原生独测失败证据并登记同一任务的有限返修。"""

import sqlite3
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from backend.config import get_development_settings
from workbench.agents.pilot import PilotDecision
from workbench.agents.pilot_developer import PilotRunId
from workbench.agents.pilot_tester import PilotCandidateTree, PilotCheckIds, PilotTestResult
from workbench.logger.llm_log import PILOT_REQUEST_ID

from . import pilot_developer as developer
from .intent.work_plan import MAX_REPAIR_ROUNDS
from .pilot_submissions import get_pilot_owner, has_recorded_submission, require_pilot_host
from .pilot_tester import (
    _IDS,
    _RESULTS,
    PilotTesterRun,
    PilotTesterSnapshot,
    _candidate_tree,
    _read_run,
    _ready_development,
    require_pilot_tester,
)
from .task_store import TaskConflictError, lock_task_store, read_task_store

type _RoundNumber = Annotated[int, Field(ge=1, le=MAX_REPAIR_ROUNDS)]
type _RepairState = Literal["reserved", "approved", "stopped", "claimed"]
_CONFIG = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)


class PilotRepairLimitError(TaskConflictError):
    """已用完同一请求的返修额度。"""


class PilotRepairReview(BaseModel):
    """原宿主发给总控的脱敏材料。问题说明本身不落库。"""

    model_config = _CONFIG
    test_run: PilotTesterRun
    round_number: _RoundNumber
    failed_check_ids: PilotCheckIds
    diagnosis: str = Field(min_length=1, max_length=512)


class PilotRepairRecord(BaseModel):
    """已确认失败的原始测试凭据，以及对应返修的登记状态。"""

    model_config = _CONFIG
    test_run: PilotTesterRun
    round_number: _RoundNumber
    state: _RepairState
    results: tuple[PilotTestResult, ...]
    repair_call_id: PilotRunId | None


def _has_repairs(db: sqlite3.Connection) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='pilot_repair_runs'"
        ).fetchone()
        is not None
    )


def _create_repairs(db: sqlite3.Connection) -> None:
    db.execute(f"""CREATE TABLE IF NOT EXISTS pilot_repair_runs (
        task_id TEXT NOT NULL REFERENCES pilot_submissions(task_id),
        round_number INTEGER NOT NULL CHECK(round_number BETWEEN 1 AND {MAX_REPAIR_ROUNDS}),
        test_call_id TEXT NOT NULL UNIQUE,
        developer_call_id TEXT NOT NULL UNIQUE,
        candidate_tree TEXT NOT NULL,
        check_ids TEXT NOT NULL,
        results TEXT NOT NULL,
        baseline_commit TEXT NOT NULL,
        allowed_paths TEXT NOT NULL,
        reported_paths TEXT NOT NULL,
        reviewed_tree TEXT NOT NULL,
        review_digest BLOB NOT NULL,
        decision_digest BLOB,
        repair_call_id TEXT UNIQUE,
        state TEXT NOT NULL CHECK(state IN ('reserved', 'approved', 'stopped', 'claimed')),
        CHECK((state='reserved') = (decision_digest IS NULL)),
        CHECK((state='claimed') = (repair_call_id IS NOT NULL)),
        PRIMARY KEY(task_id, round_number)
    ) STRICT""")


def _read_failure(
    db: sqlite3.Connection, test_run: PilotTesterRun
) -> tuple[PilotTesterSnapshot, str, str, str]:
    baseline, reported = _ready_development(db, test_run.task_id, test_run.developer_call_id)
    snapshot = _read_run(db, test_run.task_id)
    if (
        snapshot is None
        or snapshot.run != test_run
        or snapshot.state != "failed"
        or not any(item.outcome == "failed" for item in snapshot.results or ())
    ):
        raise TaskConflictError("返修只接受原候选已签收且有失败检查的独测回执")
    row = db.execute(
        "SELECT allowed_paths FROM pilot_developer_runs WHERE task_id=? AND call_id=?",
        (test_run.task_id, test_run.developer_call_id),
    ).fetchone()
    allowed = row[0]
    authorized_paths = developer._checked_paths(
        developer._PATHS.validate_json(allowed, strict=True)
    )
    reported_paths = developer._checked_paths(developer._PATHS.validate_json(reported, strict=True))
    if not reported_paths or not reported_paths <= authorized_paths:
        raise TaskConflictError("返修候选超出原开发回执或原授权范围")
    return snapshot, baseline, reported, allowed


def reserve_pilot_repair(
    test_run: PilotTesterRun,
    *,
    diagnosis: str,
    authorized: bool,
    execution_stopped: bool,
    require_failed_candidate: bool = False,
) -> PilotRepairReview:
    """在咨询总控前唯一登记一次，调用结果未知时保留登记。"""
    from .pilot_test_checks import require_pilot_check_manifest

    require_pilot_host()
    if authorized is not True or execution_stopped is not True:
        raise PermissionError("须先核实本轮返修授权和原 Agent 进程已退出")
    if (
        not isinstance(test_run, PilotTesterRun)
        or not isinstance(diagnosis, str)
        or not 1 <= len(diagnosis) <= 512
        or diagnosis != diagnosis.strip()
        or diagnosis.splitlines() != [diagnosis]
    ):
        raise ValueError("须提供原测试调用和一行可定位的脱敏缺陷说明")
    if not get_development_settings().enabled:
        raise PermissionError("工作台开发调用未启用")
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        snapshot, baseline, reported, allowed = _read_failure(db, test_run)
        _create_repairs(db)
        if (
            db.execute(
                "SELECT 1 FROM pilot_repair_runs WHERE task_id=? AND test_call_id=?",
                (test_run.task_id, test_run.call_id),
            ).fetchone()
            is not None
        ):
            raise TaskConflictError("本次独测失败已有返修登记，请回查原回执")
        previous_round, previous_state = db.execute(
            "SELECT round_number, state FROM pilot_repair_runs "
            "WHERE task_id=? ORDER BY round_number DESC LIMIT 1",
            (test_run.task_id,),
        ).fetchone() or (0, None)
        if previous_round >= MAX_REPAIR_ROUNDS:
            raise PilotRepairLimitError("已用完同一请求的三轮返修额度，须人工处理")
        if previous_state not in (None, "claimed"):
            raise TaskConflictError("上一轮返修决定未完成或总控已经停止")
        require_pilot_check_manifest(db, test_run.task_id)
        reviewed_tree = _candidate_tree(baseline, reported)
        if require_failed_candidate and reviewed_tree != test_run.candidate_tree:
            raise TaskConflictError("自动返修候选与已失败的受测版本不一致")
        review = PilotRepairReview(
            test_run=test_run,
            round_number=previous_round + 1,
            failed_check_ids=tuple(
                item.check_id for item in snapshot.results or () if item.outcome == "failed"
            ),
            diagnosis=diagnosis,
        )
        db.execute(
            "INSERT INTO pilot_repair_runs (task_id, round_number, test_call_id, "
            "developer_call_id, candidate_tree, check_ids, results, baseline_commit, "
            "allowed_paths, reported_paths, reviewed_tree, review_digest, state) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'reserved')",
            (
                test_run.task_id,
                review.round_number,
                test_run.call_id,
                test_run.developer_call_id,
                test_run.candidate_tree,
                _IDS.dump_json(test_run.check_ids).decode(),
                _RESULTS.dump_json(snapshot.results or ()).decode(),
                baseline,
                allowed,
                reported,
                reviewed_tree,
                developer._digest(review),
            ),
        )
    return review


def record_pilot_repair_decision(review: PilotRepairReview, decision: PilotDecision) -> None:
    """只签收可信宿主实际取得的本轮总控决定。"""
    require_pilot_host()
    if (
        not isinstance(review, PilotRepairReview)
        or not isinstance(decision, PilotDecision)
        or decision.action not in ("repair", "stop")
        or decision.task_id != review.test_run.task_id
    ):
        raise ValueError("总控返修决定或所属任务不符")
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        _read_failure(db, review.test_run)
        if not _has_repairs(db):
            raise TaskConflictError("找不到本次独测的返修登记")
        updated = db.execute(
            "UPDATE pilot_repair_runs SET state=?, decision_digest=? WHERE task_id=? "
            "AND round_number=? AND test_call_id=? AND review_digest=? AND state='reserved'",
            (
                "approved" if decision.action == "repair" else "stopped",
                developer._digest(decision),
                decision.task_id,
                review.round_number,
                review.test_run.call_id,
                developer._digest(review),
            ),
        )
        if updated.rowcount != 1:
            raise TaskConflictError("返修决定与原登记不符或已签收")


def claim_pilot_repair(
    *,
    test_run: PilotTesterRun,
    authorized: bool,
    role_available: bool,
    decision: PilotDecision | None = None,
) -> developer.PilotDeveloperRun:
    """仅迁移当前轮指针，存档证据、原任务和写入占用继续保留。"""
    require_pilot_host()
    if authorized is not True or role_available is not True:
        raise PermissionError("须先核实本轮返修授权和原生开发角色")
    if not isinstance(test_run, PilotTesterRun) or (
        decision is not None
        and (
            not isinstance(decision, PilotDecision)
            or decision.action != "repair"
            or decision.task_id != test_run.task_id
        )
    ):
        raise ValueError("须提供原测试调用及同号总控返修决定")
    if not get_development_settings().enabled:
        raise PermissionError("工作台开发调用未启用")
    run = developer.PilotDeveloperRun(task_id=test_run.task_id, call_id=uuid4().hex)
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        _, baseline, reported, allowed = _read_failure(db, test_run)
        record = (
            db.execute(
                "SELECT reviewed_tree, baseline_commit, allowed_paths, reported_paths, "
                "decision_digest FROM pilot_repair_runs WHERE task_id=? AND test_call_id=? "
                "AND state='approved'",
                (test_run.task_id, test_run.call_id),
            ).fetchone()
            if _has_repairs(db)
            else None
        )
        if (
            record is None
            or record[1:4] != (baseline, allowed, reported)
            or (decision is not None and record[4] != developer._digest(decision))
        ):
            raise TaskConflictError("缺少已核实的同轮总控返修决定")
        if _candidate_tree(baseline, reported) != record[0]:
            raise TaskConflictError("工作区候选在总控复核期间发生变化")
        db.execute(
            "DELETE FROM pilot_tester_runs WHERE task_id=? AND call_id=?",
            (test_run.task_id, test_run.call_id),
        )
        db.execute(
            "UPDATE pilot_developer_runs SET call_id=?, state='claimed', "
            "reported_paths=NULL WHERE task_id=?",
            (run.call_id, run.task_id),
        )
        require_pilot_tester(db, run)
        db.execute(
            "UPDATE pilot_repair_runs SET state='claimed', repair_call_id=? "
            "WHERE task_id=? AND test_call_id=?",
            (run.call_id, run.task_id, test_run.call_id),
        )
    return run


def require_pilot_repair_checks(
    db: sqlite3.Connection,
    developer_run: developer.PilotDeveloperRun,
    check_ids: PilotCheckIds,
    candidate_tree: PilotCandidateTree,
) -> None:
    """返修复验同一组检查，并验证候选已与本次失败版本不同。"""
    if not _has_repairs(db):
        return
    row = db.execute(
        "SELECT check_ids, candidate_tree FROM pilot_repair_runs "
        "WHERE task_id=? AND repair_call_id=?",
        (developer_run.task_id, developer_run.call_id),
    ).fetchone()
    if row is None:
        return
    if _IDS.validate_json(row[0], strict=True) != check_ids:
        raise ValueError("返修复验须沿用上一轮已批准的完整检查清单")
    if row[1] == candidate_tree:
        raise ValueError("返修复验候选与上轮失败版本相同")


def is_last_pilot_repair(db: sqlite3.Connection, run: developer.PilotDeveloperRun) -> bool:
    """区分最后一轮已认领返修与首次交付。"""
    return (
        _has_repairs(db)
        and db.execute(
            "SELECT 1 FROM pilot_repair_runs "
            "WHERE task_id=? AND repair_call_id=? AND round_number=?",
            (run.task_id, run.call_id, MAX_REPAIR_ROUNDS),
        ).fetchone()
        is not None
    )


def find_pilot_repair_history(*, task_id: str) -> tuple[PilotRepairRecord, ...]:
    """按原任务只读查询，留存失败证据和每轮调用关联。"""
    require_pilot_host()
    if not isinstance(task_id, str) or not PILOT_REQUEST_ID.fullmatch(task_id):
        raise ValueError("须提供完整的工作台任务编号")
    owner = get_pilot_owner()
    with read_task_store() as db:
        if db is None or not has_recorded_submission(db, task_id, owner) or not _has_repairs(db):
            return ()
        rows = db.execute(
            "SELECT round_number, state, test_call_id, developer_call_id, candidate_tree, "
            "check_ids, results, repair_call_id FROM pilot_repair_runs "
            "WHERE task_id=? ORDER BY round_number",
            (task_id,),
        ).fetchall()
    return tuple(
        PilotRepairRecord(
            test_run=PilotTesterRun(
                task_id=task_id,
                call_id=test_call_id,
                developer_call_id=developer_call_id,
                candidate_tree=candidate_tree,
                check_ids=_IDS.validate_json(check_ids, strict=True),
            ),
            round_number=round_number,
            state=state,
            results=_RESULTS.validate_json(results, strict=True),
            repair_call_id=repair_call_id,
        )
        for (
            round_number,
            state,
            test_call_id,
            developer_call_id,
            candidate_tree,
            check_ids,
            results,
            repair_call_id,
        ) in rows
    )
