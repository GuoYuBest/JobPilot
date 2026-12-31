"""按可信桌面会话登记 Pilot 的首次提交。"""

import hashlib
import os
import sqlite3
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from workbench.agents.pilot import PilotDecision
from workbench.logger.llm_log import PILOT_REQUEST_ID
from workbench.models.codex_workspace import CHILD_MARKER, in_evaluation
from workbench.monitor import get_monitor_url

from .agent_settings import (
    freeze_task_agent_settings,
    read_agent_settings,
    verify_agent_settings,
)
from .task_store import TaskConflictError, lock_task_store, read_task_store, table_exists

type PlanningStatus = Literal["unconfirmed", "decision_recorded", "failed"]


class PilotSubmission(BaseModel):
    """已有提交的查询凭据，不携带可再次派发的决定。"""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    task_id: str
    planning_status: PlanningStatus
    monitor_url: str


def require_pilot_host() -> None:
    if CHILD_MARKER in os.environ or in_evaluation():
        raise RuntimeError("Pilot 仅供日常工作台显式调用")


def get_pilot_owner() -> str:
    """从桌面宿主环境取得可信会话标识。"""
    try:
        return UUID(os.environ.get("CODEX_THREAD_ID", "")).hex
    except ValueError:
        raise PermissionError("无法核对桌面会话") from None


def validate_submission_id(submission_id: str) -> None:
    if not isinstance(submission_id, str) or not PILOT_REQUEST_ID.fullmatch(submission_id):
        raise ValueError("需提供首次提交的完整 UUID 编号")


def _has_submissions(db: sqlite3.Connection) -> bool:
    return table_exists(db, "pilot_submissions")


def _has_scenario_policy(db: sqlite3.Connection, column: str = "scenario_required") -> bool:
    return (
        db.execute(
            "SELECT 1 FROM pragma_table_info('pilot_submissions') WHERE name=?", (column,)
        ).fetchone()
        is not None
    )


def requires_scenarios(db: sqlite3.Connection, task_id: str) -> bool:
    """按首次提交时的规则核验，不让旧任务在升级后被迫更换已冻结清单。"""
    if not _has_scenario_policy(db):
        return False
    row = db.execute(
        "SELECT scenario_required FROM pilot_submissions WHERE task_id=?", (task_id,)
    ).fetchone()
    return bool(row and row[0] == 1)


def requires_targets(db: sqlite3.Connection, task_id: str) -> bool:
    if not _has_scenario_policy(db, "targets_required"):
        return False
    row = db.execute(
        "SELECT targets_required FROM pilot_submissions WHERE task_id=?", (task_id,)
    ).fetchone()
    return bool(row and row[0] == 1)


def has_recorded_submission(db: sqlite3.Connection, task_id: str, owner: str) -> bool:
    return (
        _has_submissions(db)
        and db.execute(
            "SELECT 1 FROM pilot_submissions WHERE task_id=? AND owner=? "
            "AND planning_status='decision_recorded'",
            (task_id, owner),
        ).fetchone()
        is not None
    )


def _find_submission(
    db: sqlite3.Connection, owner: str, submission_id: str
) -> PilotSubmission | None:
    row = db.execute(
        "SELECT task_id, planning_status FROM pilot_submissions WHERE owner=? AND submission_id=?",
        (owner, submission_id),
    ).fetchone()
    if row is None:
        return None
    task_id, planning_status = row
    monitor_url = get_monitor_url(task_id)
    if monitor_url is None:
        raise sqlite3.DatabaseError("无法核实已登记的 Pilot 任务编号")
    return PilotSubmission(
        task_id=task_id, planning_status=planning_status, monitor_url=monitor_url
    )


def read_pilot_submission(owner: str, submission_id: str) -> PilotSubmission | None:
    with read_task_store() as db:
        if db is None or not _has_submissions(db):
            return None
        return _find_submission(db, owner, submission_id)


def reserve_pilot_submission(
    owner: str, submission_id: str, task_id: str
) -> PilotSubmission | None:
    """返回原登记，或者在事务提交后把首次规划权交给当前调用方。"""
    existing = read_pilot_submission(owner, submission_id)
    if existing is not None:
        return existing
    snapshot = read_agent_settings()
    try:
        verify_agent_settings(snapshot)
    except (TaskConflictError, ValueError):
        # 目录探测期间另一调用可能已完成同一登记。
        existing = read_pilot_submission(owner, submission_id)
        if existing is not None:
            return existing
        raise
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS pilot_submissions (
            task_id TEXT PRIMARY KEY NOT NULL,
            owner TEXT NOT NULL,
            submission_id TEXT NOT NULL,
            planning_status TEXT NOT NULL
                CHECK(planning_status IN ('unconfirmed', 'decision_recorded', 'failed')),
            UNIQUE(owner, submission_id)
        ) STRICT""")
        existing = _find_submission(db, owner, submission_id)
        if existing is not None:
            return existing
        if (
            db.execute(
                "SELECT 1 FROM pilot_submissions WHERE task_id=? "
                "UNION ALL SELECT 1 FROM tasks WHERE request_id=?",
                (task_id, task_id),
            ).fetchone()
            is not None
        ):
            raise TaskConflictError("Pilot 任务编号已被使用")
        if not _has_scenario_policy(db):
            db.execute(
                "ALTER TABLE pilot_submissions ADD COLUMN scenario_required INTEGER "
                "NOT NULL DEFAULT 0 CHECK(scenario_required IN (0,1))"
            )
        if not _has_scenario_policy(db, "targets_required"):
            db.execute(
                "ALTER TABLE pilot_submissions ADD COLUMN targets_required INTEGER "
                "NOT NULL DEFAULT 0 CHECK(targets_required IN (0,1))"
            )
        db.execute(
            "INSERT INTO pilot_submissions"
            "(task_id,owner,submission_id,planning_status,scenario_required,targets_required) "
            "VALUES (?, ?, ?, 'unconfirmed', 1, 1)",
            (task_id, owner, submission_id),
        )
        freeze_task_agent_settings(db, task_id, verified_snapshot=snapshot)
    return None


def _digest(record: BaseModel) -> bytes:
    return hashlib.sha256(record.model_dump_json().encode("utf-8")).digest()


def _create_planning(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS pilot_planning (
        task_id TEXT PRIMARY KEY NOT NULL REFERENCES pilot_submissions(task_id),
        initial_action TEXT,
        dispatch_digest BLOB NOT NULL,
        review_status TEXT CHECK(review_status IN (
            'reviewing', 'review_failed', 'finish', 'clarify', 'stop'
        )),
        review_digest BLOB,
        CHECK((review_status IS NULL OR review_status IN ('reviewing', 'review_failed'))
              = (review_digest IS NULL))
    ) STRICT""")


def read_planning_step(db: sqlite3.Connection, task_id: str) -> str | None:
    """在宿主已核实的任务库快照上读取进度，不补写历史任务或重建可派发决定。"""
    if not table_exists(db, "pilot_planning"):
        return None
    row = db.execute(
        "SELECT initial_action, review_status FROM pilot_planning WHERE task_id=?",
        (task_id,),
    ).fetchone()
    if row is None:
        return None
    initial_action, review_status = row
    if review_status is not None:
        return str(review_status)
    if initial_action is None:
        return None
    return {"plan": "manager", "clarify": "clarify"}.get(initial_action, "stop")


def record_pilot_planning_status(
    owner: str,
    task_id: str,
    status: Literal["decision_recorded", "failed"],
    *,
    decision: PilotDecision | None = None,
) -> None:
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        updated = db.execute(
            "UPDATE pilot_submissions SET planning_status=? "
            "WHERE owner=? AND task_id=? AND planning_status='unconfirmed'",
            (status, owner, task_id),
        )
        if updated.rowcount != 1:
            raise TaskConflictError("无法核实原 Pilot 规划登记")
        if decision is not None:
            if status != "decision_recorded" or decision.task_id != task_id:
                raise TaskConflictError("首次规划决定与原任务不符")
            _create_planning(db)
            db.execute(
                "INSERT INTO pilot_planning(task_id, initial_action, dispatch_digest) "
                "VALUES (?, ?, ?)",
                (task_id, decision.action, _digest(decision)),
            )


def require_pilot_submission_owner(task_id: str) -> None:
    """核对新登记的归属，保留部署前任务的阶段记录入口。"""
    with read_task_store() as db:
        if db is None or not _has_submissions(db):
            return
        row = db.execute(
            "SELECT owner FROM pilot_submissions WHERE task_id=?", (task_id,)
        ).fetchone()
        if row is not None and row != (get_pilot_owner(),):
            raise PermissionError("无法核对原 Pilot 任务归属")
