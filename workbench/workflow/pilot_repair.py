"""保全验收缺陷的证据并登记同一任务的有限返修。"""

import sqlite3
from typing import Annotated, Literal, Self
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.config import get_development_settings
from workbench.agents.pilot import PilotDecision
from workbench.agents.pilot_developer import PilotRunId
from workbench.agents.pilot_investigation import PilotInvestigation
from workbench.agents.pilot_tester import (
    PilotCandidateTree,
    PilotCheckId,
    PilotCheckIds,
    PilotTestResult,
)
from workbench.logger.llm_log import PILOT_REQUEST_ID

from . import pilot_developer as developer
from .intent.work_plan import MAX_REPAIR_ROUNDS
from .pilot_investigation import native_investigation_requirements, sign_investigation
from .pilot_mixed_repair import (
    MixedVerification,
    PilotMixedRepair,
    bind_mixed_repair,
    pin_mixed_assertions,
    read_mixed_repair,
    verify_mixed_changes,
)
from .pilot_review import (
    PilotAuditDefect,
    PilotReviewRun,
    _get_review,
    _read_ready_scope,
    require_pilot_audit_defect,
)
from .pilot_submissions import get_pilot_owner, has_recorded_submission, require_pilot_host
from .pilot_tester import (
    _IDS,
    _RESULTS,
    PilotTesterRun,
    PilotTesterSnapshot,
    _candidate_tree,
    _changed_tree_paths,
    _read_run,
    _snapshot_candidate,
    require_pilot_tester,
)
from .task_store import TaskConflictError, lock_task_store, read_task_store, table_exists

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
    failed_check_ids: tuple[PilotCheckId, ...] = Field(max_length=32)
    diagnosis: str = Field(min_length=1, max_length=512)
    audit_run: PilotReviewRun | None = Field(default=None, exclude_if=lambda value: value is None)
    mixed: PilotMixedRepair | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def check_defect_source(self) -> Self:
        if bool(self.failed_check_ids) == (self.audit_run is not None) or (
            self.mixed is not None and self.audit_run is None
        ):
            raise ValueError("返修依据须来自独测失败或只读审查缺陷")
        return self


class PilotRepairRecord(BaseModel):
    """原测试凭据、可选审查调用及对应的返修登记状态。"""

    model_config = _CONFIG
    test_run: PilotTesterRun
    round_number: _RoundNumber
    state: _RepairState
    results: tuple[PilotTestResult, ...]
    repair_call_id: PilotRunId | None
    audit_call_id: PilotRunId | None = Field(default=None, exclude_if=lambda value: value is None)
    mixed: PilotMixedRepair | None = Field(default=None, exclude_if=lambda value: value is None)


def _has_repairs(db: sqlite3.Connection) -> bool:
    return table_exists(db, "pilot_repair_runs")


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
        audit_call_id TEXT,
        mixed TEXT,
        ready_candidate_tree TEXT,
        state TEXT NOT NULL CHECK(state IN ('reserved', 'approved', 'stopped', 'claimed')),
        CHECK((state='reserved') = (decision_digest IS NULL)),
        CHECK((state='claimed') = (repair_call_id IS NOT NULL)),
        PRIMARY KEY(task_id, round_number)
    ) STRICT""")
    if not _has_repair_column(db, "audit_call_id"):
        db.execute("ALTER TABLE pilot_repair_runs ADD COLUMN audit_call_id TEXT")
    if not _has_repair_column(db, "ready_candidate_tree"):
        db.execute("ALTER TABLE pilot_repair_runs ADD COLUMN ready_candidate_tree TEXT")
    if not _has_repair_column(db, "mixed"):
        db.execute("ALTER TABLE pilot_repair_runs ADD COLUMN mixed TEXT")


def _has_repair_column(db: sqlite3.Connection, name: str) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM pragma_table_info('pilot_repair_runs') WHERE name=?",
            (name,),
        ).fetchone()
        is not None
    )


def _read_repair_candidate(
    db: sqlite3.Connection,
    test_run: PilotTesterRun,
    audit_run: PilotReviewRun | None = None,
    verification: MixedVerification | None = None,
) -> tuple[PilotTesterSnapshot, str, str, str, PilotAuditDefect | None, PilotMixedRepair | None]:
    baseline, reported, allowed = _read_ready_scope(db, test_run)
    snapshot = _read_run(db, test_run.task_id)
    if snapshot is None or snapshot.run != test_run:
        raise TaskConflictError("返修须有原候选的测试回执")
    if audit_run is None and (
        snapshot.state != "failed"
        or not any(item.outcome == "failed" for item in snapshot.results or ())
    ):
        raise TaskConflictError("返修只接受原候选已签收且有失败检查的独测回执")
    if verification is not None:
        if not audit_run:
            raise TaskConflictError("混合返修须对应原审查")
        defect, mixed = bind_mixed_repair(db, snapshot, audit_run, verification, reported, allowed)
        return snapshot, baseline, reported, allowed, defect, mixed
    return (
        snapshot,
        baseline,
        reported,
        allowed,
        require_pilot_audit_defect(db, test_run, audit_run) if audit_run else None,
        None,
    )


def reserve_pilot_repair(
    test_run: PilotTesterRun,
    *,
    diagnosis: str | None = None,
    authorized: bool,
    execution_stopped: bool,
    require_failed_candidate: bool = False,
    audit_run: PilotReviewRun | None = None,
    verification: MixedVerification | None = None,
    expected_assertions: dict[tuple[str, str], str] | None = None,
) -> PilotRepairReview:
    """在咨询总控前唯一登记一次，调用结果未知时保留登记。"""
    from .pilot_codex import is_codex_candidate
    from .pilot_test_checks import require_pilot_check_manifest

    require_pilot_host()
    if authorized is not True or execution_stopped is not True:
        raise PermissionError("须先核实本轮返修授权和原 Agent 进程已退出")
    if not isinstance(test_run, PilotTesterRun):
        raise ValueError("须提供原测试调用")
    if (verification is None) != (expected_assertions is None):
        raise ValueError("只有混合返修须逐项核准场景断言")
    if audit_run is None:
        if (
            not isinstance(diagnosis, str)
            or not 1 <= len(diagnosis) <= 512
            or diagnosis != diagnosis.strip()
            or diagnosis.splitlines() != [diagnosis]
        ):
            raise ValueError("须提供一行可定位的脱敏缺陷说明")
    elif not isinstance(audit_run, PilotReviewRun) or diagnosis is not None:
        raise ValueError("审查返修须使用已签收的原审查缺陷说明")
    developer.require_pilot_write_access(get_development_settings())
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        if is_codex_candidate(db, test_run.task_id):
            raise TaskConflictError("Codex 验收候选须由原宿主处理，不能认领工作台返修")
        snapshot, baseline, reported, allowed, defect, mixed = _read_repair_candidate(
            db, test_run, audit_run, verification
        )
        if defect is not None:
            diagnosis = defect.diagnosis
        assert diagnosis is not None  # 独测诊断或审查证据已核实。
        _create_repairs(db)
        if (
            db.execute(
                "SELECT 1 FROM pilot_repair_runs WHERE task_id=? AND test_call_id=?",
                (test_run.task_id, test_run.call_id),
            ).fetchone()
            is not None
        ):
            raise TaskConflictError("本轮验收缺陷已有返修登记，请回查原回执")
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
        reviewed_tree = _candidate_tree(
            db, test_run.task_id, test_run.developer_call_id, baseline, reported
        )
        if (
            require_failed_candidate or audit_run is not None
        ) and reviewed_tree != test_run.candidate_tree:
            raise TaskConflictError("自动返修候选与已失败的受测版本不一致")
        if mixed is not None:
            assert expected_assertions is not None
            mixed = pin_mixed_assertions(mixed, reviewed_tree, expected_assertions)
        review = PilotRepairReview(
            test_run=test_run,
            round_number=previous_round + 1,
            failed_check_ids=tuple(
                item.check_id for item in snapshot.results or () if item.outcome == "failed"
            ),
            diagnosis=diagnosis,
            audit_run=audit_run,
            mixed=mixed,
        )
        db.execute(
            "INSERT INTO pilot_repair_runs (task_id, round_number, test_call_id, "
            "developer_call_id, candidate_tree, check_ids, results, baseline_commit, "
            "allowed_paths, reported_paths, reviewed_tree, review_digest, "
            "audit_call_id, mixed, state) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'reserved')",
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
                audit_run.call_id if audit_run else None,
                mixed.model_dump_json() if mixed else None,
            ),
        )
    return review


def _verify_mixed_registration(
    db: sqlite3.Connection,
    review: PilotRepairReview,
    test: PilotTesterSnapshot,
    baseline: str,
    reported: str,
    allowed: str,
) -> None:
    """裁决签收、重启认领和开发交接均须对应登记时的完整原件。"""
    run = test.run
    if review.mixed is None or not review.mixed.has_pins or review.audit_run is None:
        raise TaskConflictError("混合返修缺少原件")
    saved = db.execute(
        "SELECT developer_call_id,candidate_tree,check_ids,results,baseline_commit,reported_paths,"
        "allowed_paths,reviewed_tree,audit_call_id,mixed,review_digest FROM pilot_repair_runs "
        "WHERE task_id=? AND round_number=? AND test_call_id=?",
        (run.task_id, review.round_number, run.call_id),
    ).fetchone()
    if saved != (
        run.developer_call_id,
        run.candidate_tree,
        _IDS.dump_json(run.check_ids).decode(),
        _RESULTS.dump_json(test.results or ()).decode(),
        baseline,
        reported,
        allowed,
        run.candidate_tree,
        review.audit_run.call_id,
        review.mixed.model_dump_json(),
        developer._digest(review),
    ):
        raise TaskConflictError("混合返修原件或登记义务已变化")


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
        test, baseline, reported, allowed, defect, mixed = _read_repair_candidate(
            db,
            review.test_run,
            review.audit_run,
            review.mixed.verification if review.mixed else None,
        )
        if mixed != review.mixed or defect is not None and defect.diagnosis != review.diagnosis:
            raise TaskConflictError("只读审查缺陷与本轮总控复核材料不一致")
        if not _has_repairs(db):
            raise TaskConflictError("找不到本次独测的返修登记")
        if mixed:
            _verify_mixed_registration(db, review, test, baseline, reported, allowed)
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
    developer.verify_pilot_launch_settings(test_run.task_id, direct=False)
    run = developer.PilotDeveloperRun(task_id=test_run.task_id, call_id=uuid4().hex)
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        if not _has_repairs(db):
            raise TaskConflictError("缺少已核实的同轮总控返修决定")
        _create_repairs(db)
        record = db.execute(
            "SELECT reviewed_tree, baseline_commit, allowed_paths, reported_paths, "
            "decision_digest, audit_call_id, round_number, review_digest, mixed "
            "FROM pilot_repair_runs "
            "WHERE task_id=? AND test_call_id=? AND state='approved'",
            (test_run.task_id, test_run.call_id),
        ).fetchone()
        if record is None:
            raise TaskConflictError("缺少已核实的同轮总控返修决定")
        audit = (
            _get_review(
                db,
                test_run.task_id,
                call_id=record[5],
            )
            if record[5] is not None
            else None
        )
        if record[5] is not None and audit is None:
            raise TaskConflictError("无法核实原审查缺陷的返修依据")
        stored = read_mixed_repair(record[8])
        test, baseline, reported, allowed, defect, mixed = _read_repair_candidate(
            db,
            test_run,
            audit.run if audit else None,
            stored.verification if stored else None,
        )
        if defect is not None:
            expected = PilotRepairReview(
                test_run=test_run,
                round_number=record[6],
                failed_check_ids=(),
                diagnosis=defect.diagnosis,
                audit_run=audit.run if audit else None,
                mixed=mixed,
            )
            if mixed != stored or developer._digest(expected) != record[7]:
                raise TaskConflictError("恢复时的审查缺陷与总控已核实的缺陷不一致")
            if mixed:
                _verify_mixed_registration(db, expected, test, baseline, reported, allowed)
        if record[1:4] != (baseline, allowed, reported) or (
            decision is not None and record[4] != developer._digest(decision)
        ):
            raise TaskConflictError("缺少已核实的同轮总控返修决定")
        if (
            _candidate_tree(db, test_run.task_id, test_run.developer_call_id, baseline, reported)
            != record[0]
        ):
            raise TaskConflictError("工作区候选在总控复核期间发生变化")
        replace_native_candidate(db, test_run, run)
        db.execute(
            "UPDATE pilot_repair_runs SET state='claimed', repair_call_id=? "
            "WHERE task_id=? AND test_call_id=?",
            (run.call_id, run.task_id, test_run.call_id),
        )
    return run


def claimed_mixed_repair(
    db: sqlite3.Connection, task_id: str, call_id: str
) -> tuple[str, PilotMixedRepair] | None:
    """开发调用已切换，改用归档独测与旧树。此时不得以新工作树重验旧审查。"""
    if not _has_repair_column(db, "mixed"):
        return None
    row = db.execute(
        "SELECT round_number,audit_call_id,check_ids,results,reported_paths,mixed "
        "FROM pilot_repair_runs WHERE task_id=? AND repair_call_id=? AND state='claimed'",
        (task_id, call_id),
    ).fetchone()
    if row is None:
        return None
    number, audit_id, ids, results, reported, payload = row
    audit = _get_review(db, task_id, call_id=audit_id) if audit_id else None
    if payload is None:
        if audit and audit.state == "blocked":
            raise TaskConflictError("受阻审查缺少混合返修归档")
        return None
    stored = read_mixed_repair(payload)
    scope = db.execute(
        "SELECT baseline_commit,allowed_paths FROM pilot_developer_runs WHERE task_id=?",
        (task_id,),
    ).fetchone()
    if not audit or not stored or not scope:
        raise TaskConflictError("混合返修归档不完整")
    run = PilotTesterRun(
        task_id=task_id,
        developer_call_id=audit.run.developer_call_id,
        call_id=audit.run.test_call_id,
        candidate_tree=audit.run.candidate_tree,
        check_ids=_IDS.validate_json(ids, strict=True),
    )
    test = PilotTesterSnapshot(
        run=run, state="passed", results=_RESULTS.validate_json(results, strict=True)
    )
    baseline, allowed = scope
    defect, mixed = bind_mixed_repair(
        db, test, audit.run, stored.verification, reported, allowed, archived=True
    )
    review = PilotRepairReview(
        test_run=run,
        round_number=number,
        failed_check_ids=(),
        diagnosis=defect.diagnosis,
        audit_run=audit.run,
        mixed=mixed,
    )
    _verify_mixed_registration(db, review, test, baseline, reported, allowed)
    return run.candidate_tree, mixed


def replace_native_candidate(
    db: sqlite3.Connection, test: PilotTesterRun, run: developer.PilotDeveloperRun
) -> None:
    """在原事务已归档旧轮后，移动开发调用并要求重新完整独测。"""
    if (
        test.task_id != run.task_id
        or not db.execute(
            "DELETE FROM pilot_tester_runs WHERE task_id=? AND developer_call_id=? AND call_id=?",
            (test.task_id, test.developer_call_id, test.call_id),
        ).rowcount
    ):
        raise TaskConflictError("原独测调用已变化")
    if not db.execute(
        "UPDATE pilot_developer_runs SET call_id=?,state='claimed',reported_paths=NULL "
        "WHERE task_id=? AND call_id=? AND state='ready'",
        (run.call_id, run.task_id, test.developer_call_id),
    ).rowcount:
        raise TaskConflictError("原开发调用已变化")
    require_pilot_tester(db, run)


def sign_pilot_repair_candidate(
    db: sqlite3.Connection,
    run: developer.PilotDeveloperRun,
    baseline: str,
    allowed_paths: frozenset[str],
    reported_paths: frozenset[str],
    investigation: PilotInvestigation | None = None,
) -> tuple[str, ...] | None:
    """同一签收事务内将返修回执与实际变更、最终候选绑定。"""
    row = None
    if _has_repairs(db):
        row = db.execute(
            "SELECT reviewed_tree, candidate_tree FROM pilot_repair_runs "
            "WHERE task_id=? AND repair_call_id=? AND state='claimed'",
            (run.task_id, run.call_id),
        ).fetchone()
    if row is None:
        if investigation is not None:
            raise ValueError("首次开发不接受返修排查回执")
        return None
    reviewed_tree, failed_tree = row
    tree, paths = _snapshot_candidate(baseline, allowed_paths=allowed_paths)
    if tree in (reviewed_tree, failed_tree):
        raise ValueError("返修签收候选与返修起点或上轮失败版本相同")
    round_paths = _changed_tree_paths(reviewed_tree, tree)
    if not round_paths <= allowed_paths:
        raise ValueError("本轮返修包含核准范围外的文件")
    if reported_paths not in (round_paths, paths):
        raise ValueError("返修回执与本轮或原基线的实际变更范围不符")
    _create_repairs(db)
    if mixed := claimed_mixed_repair(db, run.task_id, run.call_id):
        verify_mixed_changes(mixed[1], reviewed_tree, tree, round_paths)
    required = native_investigation_requirements(db, run.task_id, run.call_id)
    if required:
        sign_investigation(db, run.task_id, run.call_id, tree, required, investigation)
    elif investigation is not None:
        raise ValueError("本次返修没有同类排查要求")
    db.execute(
        "UPDATE pilot_repair_runs SET ready_candidate_tree=? WHERE task_id=? AND repair_call_id=?",
        (tree, run.task_id, run.call_id),
    )
    return tuple(sorted(paths))


def require_pilot_repair_checks(
    db: sqlite3.Connection,
    developer_run: developer.PilotDeveloperRun,
    check_ids: PilotCheckIds,
    candidate_tree: PilotCandidateTree,
) -> None:
    """返修复验须使用同一组检查及已签收的新候选。"""
    if not _has_repairs(db):
        return
    ready_column = (
        "ready_candidate_tree" if _has_repair_column(db, "ready_candidate_tree") else "NULL"
    )
    row = db.execute(
        f"SELECT check_ids, candidate_tree, {ready_column} FROM pilot_repair_runs "
        "WHERE task_id=? AND repair_call_id=?",
        (developer_run.task_id, developer_run.call_id),
    ).fetchone()
    if row is None:
        return
    previous_check_ids, failed_tree, ready_tree = row
    if ready_tree is None:
        raise TaskConflictError("返修复验缺少签收候选树，无法核实原签收版本")
    if _IDS.validate_json(previous_check_ids, strict=True) != check_ids:
        raise ValueError("返修复验须沿用上一轮已批准的完整检查清单")
    if failed_tree == candidate_tree:
        raise ValueError("返修复验候选与上轮失败版本相同")
    if ready_tree != candidate_tree:
        raise ValueError("返修复验候选树与已签收的候选不一致")


def is_last_pilot_repair(db: sqlite3.Connection, run: developer.PilotDeveloperRun) -> bool:
    """区分最后一轮已认领返修与首次交付。"""
    from .pilot_codex import count_codex_repairs, is_codex_candidate

    if is_codex_candidate(db, run.task_id):
        return count_codex_repairs(db, run.task_id, run.call_id) >= MAX_REPAIR_ROUNDS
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
    """按原任务只读查询，留存验收证据和每轮调用关联。"""
    require_pilot_host()
    if not isinstance(task_id, str) or not PILOT_REQUEST_ID.fullmatch(task_id):
        raise ValueError("须提供完整的工作台任务编号")
    owner = get_pilot_owner()
    with read_task_store() as db:
        if db is None or not has_recorded_submission(db, task_id, owner) or not _has_repairs(db):
            return ()
        audit_column = "audit_call_id" if _has_repair_column(db, "audit_call_id") else "NULL"
        mixed_column = "mixed" if _has_repair_column(db, "mixed") else "NULL"
        rows = db.execute(
            "SELECT round_number, state, test_call_id, developer_call_id, candidate_tree, "
            f"check_ids, results, repair_call_id, {audit_column}, {mixed_column} "
            "FROM pilot_repair_runs "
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
            audit_call_id=audit_call_id,
            mixed=read_mixed_repair(mixed),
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
            audit_call_id,
            mixed,
        ) in rows
    )
