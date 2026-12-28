"""同号原生只读审查的认领、候选核验和回执。"""

import sqlite3
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, StringConstraints, field_validator

from backend.config import get_development_settings
from workbench.agents.pilot_developer import PilotRunId
from workbench.agents.pilot_tester import PilotCandidateTree
from workbench.logger import configure_llm_logging
from workbench.logger.llm_log import log_pilot_stage
from workbench.monitor.backend.json_body import parse_unique_json

from . import pilot_developer as developer
from .pilot_submissions import get_pilot_owner, has_recorded_submission, require_pilot_host
from .pilot_tester import PilotTesterRun, _candidate_tree, _read_run, _ready_development
from .task_store import TaskConflictError, lock_task_store, read_task_store

type PilotReviewOutcome = Literal["passed", "blocked", "defects"]
type _ReviewState = Literal["claimed", "started", "passed", "blocked", "defects"]


class PilotReviewRun(BaseModel):
    """绑定同一候选的开发、独测和审查调用。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)
    task_id: PilotRunId
    developer_call_id: PilotRunId
    test_call_id: PilotRunId
    call_id: PilotRunId
    candidate_tree: PilotCandidateTree


class PilotReviewSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    run: PilotReviewRun
    state: _ReviewState


class _Report(PilotReviewRun):
    status: PilotReviewOutcome
    summary: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]

    @field_validator("summary")
    @classmethod
    def _check_summary(cls, value: str) -> str:
        if value.splitlines() != [value]:
            raise ValueError("只读审查摘要须为单行")
        return value


def _get_review(db: sqlite3.Connection, task_id: str) -> PilotReviewSnapshot | None:
    if (
        db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='pilot_audit_runs'"
        ).fetchone()
        is None
    ):
        return None
    row = db.execute(
        "SELECT developer_call_id, test_call_id, call_id, candidate_tree, state "
        "FROM pilot_audit_runs WHERE task_id=?",
        (task_id,),
    ).fetchone()
    if row is None:
        return None
    return PilotReviewSnapshot(
        run=PilotReviewRun(
            task_id=task_id,
            developer_call_id=row[0],
            test_call_id=row[1],
            call_id=row[2],
            candidate_tree=row[3],
        ),
        state=row[4],
    )


def find_pilot_review(task_id: str) -> PilotReviewSnapshot | None:
    """回查原宿主保存的审查状态。"""
    require_pilot_host()
    owner = get_pilot_owner()
    with read_task_store() as db:
        if db is None or not has_recorded_submission(db, task_id, owner):
            return None
        return _get_review(db, task_id)


def _verify_candidate(db: sqlite3.Connection, run: PilotReviewRun) -> tuple[str, tuple[str, ...]]:
    baseline, reported = _ready_development(db, run.task_id, run.developer_call_id)
    test = _read_run(db, run.task_id)
    if (
        test is None
        or test.state != "passed"
        or test.run.call_id != run.test_call_id
        or test.run.developer_call_id != run.developer_call_id
        or test.run.candidate_tree != run.candidate_tree
        or _candidate_tree(baseline, reported) != run.candidate_tree
    ):
        raise TaskConflictError("只读审查须对应当前已经通过独测的候选")
    return baseline, developer._PATHS.validate_json(reported, strict=True)


def claim_pilot_review(test: PilotTesterRun) -> tuple[PilotReviewSnapshot, bool]:
    """在派发前持久绑定只读审查，重复调用只返回原认领。"""
    require_pilot_host()
    run = PilotReviewRun(
        task_id=test.task_id,
        developer_call_id=test.developer_call_id,
        test_call_id=test.call_id,
        call_id=uuid4().hex,
        candidate_tree=test.candidate_tree,
    )
    configure_llm_logging(get_development_settings().logging)
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        _verify_candidate(db, run)
        existing = _get_review(db, run.task_id)
        if existing is not None:
            if existing.run != run.model_copy(update={"call_id": existing.run.call_id}):
                raise TaskConflictError("只读审查已绑定其他候选")
            return existing, False
        db.execute("""CREATE TABLE IF NOT EXISTS pilot_audit_runs (
            task_id TEXT PRIMARY KEY NOT NULL REFERENCES pilot_developer_runs(task_id),
            developer_call_id TEXT NOT NULL,
            test_call_id TEXT NOT NULL UNIQUE,
            call_id TEXT NOT NULL UNIQUE,
            candidate_tree TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN (
                'claimed', 'started', 'passed', 'blocked', 'defects'
            ))
        ) STRICT""")
        db.execute(
            "INSERT INTO pilot_audit_runs VALUES (?, ?, ?, ?, ?, 'claimed')",
            (run.task_id, run.developer_call_id, run.test_call_id, run.call_id, run.candidate_tree),
        )
    log_pilot_stage("pilot.audit.claimed", request_id=run.task_id)
    return PilotReviewSnapshot(run=run, state="claimed"), True


def _verify_stage(
    db: sqlite3.Connection, run: PilotReviewRun, state: Literal["claimed", "started"]
) -> tuple[str, tuple[str, ...]]:
    candidate = _verify_candidate(db, run)
    stored = _get_review(db, run.task_id)
    if stored != PilotReviewSnapshot(run=run, state=state):
        raise TaskConflictError("无法核实原只读审查调用或阶段")
    return candidate


def verify_pilot_review_candidate(
    run: PilotReviewRun, *, state: Literal["claimed", "started"] = "claimed"
) -> tuple[str, tuple[str, ...]]:
    """核实原生审查可读取的基线和批准变更路径。"""
    require_pilot_host()
    with read_task_store() as db:
        if db is None:
            raise TaskConflictError("无法读取原只读审查调用")
        return _verify_stage(db, run, state)


def record_pilot_review_started(run: PilotReviewRun) -> None:
    """仅在可信宿主核实独立角色已启动后签收。"""
    require_pilot_host()
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        _verify_stage(db, run, "claimed")
        db.execute("UPDATE pilot_audit_runs SET state='started' WHERE call_id=?", (run.call_id,))
    log_pilot_stage("pilot.audit.started", request_id=run.task_id)


def record_pilot_review_returned(run: PilotReviewRun, report: str) -> PilotReviewSnapshot:
    """签收已经核实角色来源且退出的原始回执。"""
    require_pilot_host()
    if not isinstance(report, str) or len(report) > 4096:
        raise ValueError("只读审查回执格式无效")
    parse_unique_json(report)
    parsed = _Report.model_validate_json(report)
    if PilotReviewRun.model_validate(parsed.model_dump(exclude={"status", "summary"})) != run:
        raise ValueError("只读审查回执与原调用不一致")
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        _verify_stage(db, run, "started")
        db.execute(
            "UPDATE pilot_audit_runs SET state=? WHERE call_id=?", (parsed.status, run.call_id)
        )
    log_pilot_stage(f"pilot.audit.{parsed.status}", request_id=run.task_id)
    return PilotReviewSnapshot(run=run, state=parsed.status)


def verify_review_before_delivery(
    db: sqlite3.Connection, developer_run: developer.PilotDeveloperRun
) -> None:
    """已进入 Pilot 审查的任务须有受测候选对应的通过回执。"""
    review = _get_review(db, developer_run.task_id)
    if review is None:
        return
    if review.state != "passed" or review.run.developer_call_id != developer_run.call_id:
        raise TaskConflictError("须有原候选的独立只读审查通过回执")
    test = _read_run(db, developer_run.task_id)
    if (
        test is None
        or test.run.call_id != review.run.test_call_id
        or test.run.candidate_tree != review.run.candidate_tree
    ):
        raise TaskConflictError("只读审查与交付候选不一致")
