"""同号原生只读审查的认领、候选核验和回执。"""

import sqlite3
from typing import Annotated, Literal, Self
from uuid import uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
    field_validator,
    model_validator,
)

from backend.config import get_development_settings
from workbench.agents.pilot_developer import PilotRunId
from workbench.agents.pilot_tester import PilotCandidateTree
from workbench.logger import configure_llm_logging
from workbench.logger.llm_log import log_pilot_stage
from workbench.monitor.backend.json_body import parse_unique_json
from workbench.tools.tool_scope import redact_source

from . import pilot_developer as developer
from .pilot_submissions import get_pilot_owner, has_recorded_submission, require_pilot_host
from .pilot_tester import PilotTesterRun, _candidate_tree, _read_run, _ready_development
from .task_store import TaskConflictError, lock_task_store, read_task_store
from .workspace_write import workspace_scope

type PilotReviewOutcome = Literal["passed", "blocked", "defects"]
type _ReviewState = Literal["claimed", "started", "passed", "blocked", "defects"]
type PilotReviewBlockReason = Literal[
    "output_truncated", "tool_unavailable", "evidence_unavailable"
]
type ReviewRecoveryStep = Literal["output_budget_raised", "tool_restored", "evidence_restored"]
_RECOVERY_STEPS: dict[str, str] = {
    "output_truncated": "output_budget_raised",
    "tool_unavailable": "tool_restored",
    "evidence_unavailable": "evidence_restored",
}


class PilotReviewRetry(BaseModel):
    """原宿主显式确认技术阻塞已处理后，申请对同一候选续审。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)
    blocked_call_id: PilotRunId
    test_call_id: PilotRunId
    candidate_tree: PilotCandidateTree
    reason: PilotReviewBlockReason
    recovery_step: ReviewRecoveryStep
    execution_stopped: StrictBool
    recovery_verified: StrictBool
    output_token_budget: Annotated[int, Field(gt=0, le=100_000)] | None = None

    @model_validator(mode="after")
    def _check_recovery(self) -> Self:
        if (
            self.execution_stopped is not True
            or self.recovery_verified is not True
            or _RECOVERY_STEPS[self.reason] != self.recovery_step
        ):
            raise ValueError("须核实原审查已退出及对应的补证条件")
        if self.recovery_step == "output_budget_raised":
            if self.output_token_budget is None:
                raise ValueError("输出截断续审须提供已核实的工具输出预算")
        elif "output_token_budget" in self.model_fields_set:
            raise ValueError("仅提高输出预算的续审可以提供输出预算")
        return self


class PilotReviewRun(BaseModel):
    """绑定同一候选的开发、独测和审查调用。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)
    task_id: PilotRunId
    developer_call_id: PilotRunId
    test_call_id: PilotRunId
    call_id: PilotRunId
    candidate_tree: PilotCandidateTree


class PilotAuditDefect(BaseModel):
    """已核对受审候选范围的缺陷位置和脱敏说明。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)
    path: str
    summary: str


class PilotReviewSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    run: PilotReviewRun
    state: _ReviewState
    defect: PilotAuditDefect | None = Field(default=None, exclude_if=lambda value: value is None)
    block_reason: PilotReviewBlockReason | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    retry_of: PilotRunId | None = Field(default=None, exclude_if=lambda value: value is None)


class _Report(PilotReviewRun):
    status: PilotReviewOutcome
    summary: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]

    @field_validator("summary")
    @classmethod
    def _check_summary(cls, value: str) -> str:
        if value.splitlines() != [value]:
            raise ValueError("只读审查摘要须为单行")
        return value


def _ensure_review_history(db: sqlite3.Connection) -> None:
    has_history = _has_review_history(db)
    if has_history and _has_review_retry(db):
        return
    if has_history:
        db.execute("ALTER TABLE pilot_audit_history RENAME TO pilot_audit_previous")
    db.execute("""CREATE TABLE pilot_audit_history (
        sequence INTEGER PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES pilot_developer_runs(task_id),
        developer_call_id TEXT NOT NULL,
        test_call_id TEXT NOT NULL,
        call_id TEXT NOT NULL UNIQUE,
        candidate_tree TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('claimed', 'started', 'passed', 'blocked', 'defects')),
        defect TEXT CHECK(defect IS NULL OR state='defects'),
        block_reason TEXT CHECK(block_reason IS NULL OR (
            state='blocked' AND block_reason IN (
                'output_truncated', 'tool_unavailable', 'evidence_unavailable'
            )
        )),
        retry_of TEXT UNIQUE REFERENCES pilot_audit_history(call_id)
    ) STRICT""")
    if has_history:
        db.execute(
            "INSERT INTO pilot_audit_history "
            "(sequence, task_id, developer_call_id, test_call_id, call_id, "
            "candidate_tree, state, defect) "
            "SELECT sequence, task_id, developer_call_id, test_call_id, call_id, "
            "candidate_tree, state, defect FROM pilot_audit_previous"
        )
        db.execute("DROP TABLE pilot_audit_previous")
    db.execute("CREATE INDEX pilot_audit_task ON pilot_audit_history(task_id)")
    db.execute(
        "CREATE UNIQUE INDEX pilot_audit_initial ON pilot_audit_history(test_call_id) "
        "WHERE retry_of IS NULL"
    )
    if not has_history and _has_legacy_reviews(db):
        db.execute(
            "INSERT INTO pilot_audit_history "
            "(task_id, developer_call_id, test_call_id, call_id, candidate_tree, state, defect) "
            "SELECT task_id, developer_call_id, test_call_id, call_id, candidate_tree, state, NULL "
            "FROM pilot_audit_runs"
        )


def _has_review_history(db: sqlite3.Connection) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='pilot_audit_history'"
        ).fetchone()
        is not None
    )


def _has_review_retry(db: sqlite3.Connection) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM pragma_table_info('pilot_audit_history') WHERE name='retry_of'"
        ).fetchone()
        is not None
    )


def _has_legacy_reviews(db: sqlite3.Connection) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='pilot_audit_runs'"
        ).fetchone()
        is not None
    )


def _get_review(
    db: sqlite3.Connection,
    task_id: str,
    *,
    call_id: str | None = None,
    test_call_id: str | None = None,
) -> PilotReviewSnapshot | None:
    args = (task_id, call_id, call_id, test_call_id, test_call_id)
    row = None
    if _has_review_history(db):
        retry_fields = "block_reason, retry_of" if _has_review_retry(db) else "NULL, NULL"
        row = db.execute(
            "SELECT developer_call_id, test_call_id, call_id, candidate_tree, state, defect, "
            f"{retry_fields} "
            "FROM pilot_audit_history WHERE task_id=? AND (? IS NULL OR call_id=?) "
            "AND (? IS NULL OR test_call_id=?) ORDER BY sequence DESC LIMIT 1",
            args,
        ).fetchone()
    elif _has_legacy_reviews(db):
        row = db.execute(
            "SELECT developer_call_id, test_call_id, call_id, candidate_tree, state, "
            "NULL, NULL, NULL "
            "FROM pilot_audit_runs WHERE task_id=? AND (? IS NULL OR call_id=?) "
            "AND (? IS NULL OR test_call_id=?)",
            args,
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
        defect=PilotAuditDefect.model_validate_json(row[5]) if row[5] is not None else None,
        block_reason=row[6],
        retry_of=row[7],
    )


def find_pilot_review(task_id: str, *, call_id: str | None = None) -> PilotReviewSnapshot | None:
    """回查原宿主保存的最新审查状态，或按调用编号读取某轮记录。"""
    require_pilot_host()
    owner = get_pilot_owner()
    with read_task_store() as db:
        if db is None or not has_recorded_submission(db, task_id, owner):
            return None
        return _get_review(db, task_id, call_id=call_id)


def require_pilot_workflow_review(run: developer.PilotDeveloperRun) -> None:
    """工作流接手后，后续候选不能通过手工入口跳过只读审查。"""
    require_pilot_host()
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        if not has_recorded_submission(
            db, run.task_id, get_pilot_owner()
        ) or not developer._has_runs(db):
            raise PermissionError("无法核实原开发任务归属")
        if db.execute(
            "SELECT 1 FROM pilot_developer_runs WHERE task_id=? AND call_id=? "
            "AND state IN ('claimed', 'started', 'ready')",
            (run.task_id, run.call_id),
        ).fetchone() is None or db.execute(
            "SELECT request_id FROM workspace_writers WHERE scope=?",
            (workspace_scope(developer._ROOT),),
        ).fetchone() != (run.task_id,):
            raise TaskConflictError("无法核实工作流接手的当前开发调用和写入占用")
        db.execute("""CREATE TABLE IF NOT EXISTS pilot_audit_requirements (
            task_id TEXT PRIMARY KEY NOT NULL REFERENCES pilot_developer_runs(task_id)
        ) STRICT""")
        db.execute("INSERT OR IGNORE INTO pilot_audit_requirements VALUES (?)", (run.task_id,))


def _verify_candidate(db: sqlite3.Connection, run: PilotReviewRun) -> tuple[str, tuple[str, ...]]:
    baseline, reported = _ready_development(db, run.task_id, run.developer_call_id)
    test = _read_run(db, run.task_id)
    if (
        test is None
        or test.state != "passed"
        or test.run.call_id != run.test_call_id
        or test.run.developer_call_id != run.developer_call_id
        or test.run.candidate_tree != run.candidate_tree
        or _candidate_tree(db, run.task_id, run.developer_call_id, baseline, reported)
        != run.candidate_tree
    ):
        raise TaskConflictError("只读审查须对应当前已经通过独测的候选")
    return baseline, developer._PATHS.validate_json(reported, strict=True)


def claim_pilot_review(
    test: PilotTesterRun, *, retry: PilotReviewRetry | None = None, is_automatic: bool = False
) -> tuple[PilotReviewSnapshot, bool]:
    """在派发前持久绑定只读审查，重复调用只返回原认领。"""
    require_pilot_host()
    if is_automatic and retry is None:
        raise ValueError("自动续审须提供原受阻审查的补证依据")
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
        _ensure_review_history(db)
        existing = _get_review(db, run.task_id, test_call_id=run.test_call_id)
        retry_of = None
        if retry is not None:
            retry_of = retry.blocked_call_id
            if already_claimed := _verify_review_retry(
                db, run, existing, retry, is_automatic=is_automatic
            ):
                return already_claimed, False
        elif existing is not None:
            if existing.run != run.model_copy(update={"call_id": existing.run.call_id}):
                raise TaskConflictError("只读审查已绑定其他候选")
            return existing, False
        db.execute(
            "INSERT INTO pilot_audit_history "
            "(task_id, developer_call_id, test_call_id, call_id, candidate_tree, state, retry_of) "
            "VALUES (?, ?, ?, ?, ?, 'claimed', ?)",
            (
                run.task_id,
                run.developer_call_id,
                run.test_call_id,
                run.call_id,
                run.candidate_tree,
                retry_of,
            ),
        )
    event = "pilot.audit.retry_claimed" if retry_of is not None else "pilot.audit.claimed"
    log_pilot_stage(event, request_id=run.task_id)
    return PilotReviewSnapshot(run=run, state="claimed", retry_of=retry_of), True


def _verify_review_retry(
    db: sqlite3.Connection,
    run: PilotReviewRun,
    latest: PilotReviewSnapshot | None,
    retry: PilotReviewRetry,
    *,
    is_automatic: bool,
) -> PilotReviewSnapshot | None:
    previous = _get_review(db, run.task_id, call_id=retry.blocked_call_id)
    if (
        previous is None
        or previous.state != "blocked"
        or previous.block_reason != retry.reason
        or previous.run != run.model_copy(update={"call_id": retry.blocked_call_id})
        or retry.test_call_id != run.test_call_id
        or retry.candidate_tree != run.candidate_tree
        or is_automatic
        and (previous.retry_of is not None or retry.reason != "output_truncated")
    ):
        raise TaskConflictError("须对应同一候选且已核实技术原因的受阻审查")
    existing = db.execute(
        "SELECT call_id FROM pilot_audit_history WHERE retry_of=?", (retry.blocked_call_id,)
    ).fetchone()
    if existing is not None:
        found = _get_review(db, run.task_id, call_id=existing[0])
        if found is None:
            raise TaskConflictError("无法核实已认领的续审")
        return found
    if latest != previous:
        raise TaskConflictError("仅可续审当前受阻的审查")
    return None


def _verify_stage(
    db: sqlite3.Connection, run: PilotReviewRun, state: Literal["claimed", "started"]
) -> tuple[str, tuple[str, ...]]:
    candidate = _verify_candidate(db, run)
    stored = _get_review(db, run.task_id, call_id=run.call_id)
    if stored is None or stored.run != run or stored.state != state:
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
    from .pilot_native_run import require_verified_native_launch

    require_pilot_host()
    if not isinstance(run, PilotReviewRun):
        raise ValueError("须提供原只读审查调用")
    require_verified_native_launch(run.task_id, "reviewer", run.call_id)
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        _verify_stage(db, run, "claimed")
        _ensure_review_history(db)
        db.execute("UPDATE pilot_audit_history SET state='started' WHERE call_id=?", (run.call_id,))
    log_pilot_stage("pilot.audit.started", request_id=run.task_id)


def record_pilot_review_returned(run: PilotReviewRun, report: str) -> PilotReviewSnapshot:
    """签收已经核实角色来源且退出的原始回执。"""
    from .pilot_repair import is_last_pilot_repair

    require_pilot_host()
    if not isinstance(report, str) or len(report) > 4096:
        raise ValueError("只读审查回执格式无效")
    parse_unique_json(report)
    parsed = _Report.model_validate_json(report)
    if PilotReviewRun.model_validate(parsed.model_dump(exclude={"status", "summary"})) != run:
        raise ValueError("只读审查回执与原调用不一致")
    reason = (
        parsed.summary if parsed.status == "blocked" and parsed.summary in _RECOVERY_STEPS else None
    )
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        _, reported = _verify_stage(db, run, "started")
        defect = _defect_from_report(parsed, reported)
        _ensure_review_history(db)
        db.execute(
            "UPDATE pilot_audit_history SET state=?, defect=?, block_reason=? WHERE call_id=?",
            (parsed.status, defect.model_dump_json() if defect else None, reason, run.call_id),
        )
        snapshot = _get_review(db, run.task_id, call_id=run.call_id)
        assert snapshot is not None
        exhausted = defect is not None and is_last_pilot_repair(
            db,
            developer.PilotDeveloperRun(task_id=run.task_id, call_id=run.developer_call_id),
        )
    log_pilot_stage(f"pilot.audit.{parsed.status}", request_id=run.task_id)
    if exhausted:
        log_pilot_stage("pilot.repair.exhausted", request_id=run.task_id)
    return snapshot


def _defect_from_report(report: _Report, paths: tuple[str, ...]) -> PilotAuditDefect | None:
    if report.status != "defects":
        return None
    path, separator, summary = report.summary.partition(" | ")
    if (
        not separator
        or path not in paths
        or not summary
        or summary != summary.strip()
        or " | " in summary
        or not report.summary.isprintable()
        or redact_source(report.summary) != report.summary
    ):
        return None
    return PilotAuditDefect(path=path, summary=summary)


def require_pilot_audit_defect(
    db: sqlite3.Connection, test_run: PilotTesterRun, review_run: PilotReviewRun
) -> PilotAuditDefect:
    """校验原审查回执与独测、候选和当前写入授权一致。"""
    stored = _get_review(db, test_run.task_id, call_id=review_run.call_id)
    if (
        stored is None
        or stored.run != review_run
        or stored.state != "defects"
        or stored.defect is None
        or review_run.test_call_id != test_run.call_id
        or review_run.developer_call_id != test_run.developer_call_id
        or review_run.candidate_tree != test_run.candidate_tree
    ):
        raise TaskConflictError("返修须有同轮已核实且可定位的只读审查缺陷")
    _, reported = _verify_candidate(db, review_run)
    if stored.defect.path not in reported:
        raise TaskConflictError("审查缺陷路径不在受审候选范围内")
    return stored.defect


def verify_review_before_delivery(
    db: sqlite3.Connection, developer_run: developer.PilotDeveloperRun
) -> None:
    """已进入 Pilot 审查的任务须有受测候选对应的通过回执。"""
    review = _get_review(db, developer_run.task_id)
    if review is None:
        if (
            db.execute(
                "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='pilot_audit_requirements'"
            ).fetchone()
            is not None
            and db.execute(
                "SELECT 1 FROM pilot_audit_requirements WHERE task_id=?", (developer_run.task_id,)
            ).fetchone()
            is not None
        ):
            raise TaskConflictError("工作流交付须有当前候选的只读审查通过回执")
        return
    if review.state != "passed" or review.run.developer_call_id != developer_run.call_id:
        raise TaskConflictError("须有原候选的独立只读审查通过回执")
    test = _read_run(db, developer_run.task_id)
    if (
        test is None
        or test.state != "passed"
        or test.run.call_id != review.run.test_call_id
        or test.run.candidate_tree != review.run.candidate_tree
    ):
        raise TaskConflictError("只读审查与交付候选不一致")
