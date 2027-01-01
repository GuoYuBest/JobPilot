"""按原失败调用逐项核对排查回执。与修订候选同事务签收，不保存说明原文。"""

import sqlite3
import unicodedata
from typing import NamedTuple

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from workbench.agents.pilot_investigation import (
    PilotInvestigation,
    PilotInvestigationOutcome,
    PilotRunId,
)
from workbench.agents.pilot_tester import PilotCandidateTree, PilotCheckId, PilotTestResult
from workbench.tools.tool_scope import redact_source

from .pilot_review import _UNSAFE_SUMMARY, _get_review
from .pilot_submissions import (
    _digest,
    get_pilot_owner,
    has_recorded_submission,
    require_pilot_host,
    requires_scenarios,
)
from .pilot_tester import _RESULTS, PilotTesterSnapshot
from .task_store import TaskConflictError, read_task_store, table_exists


class PilotInvestigationResult(NamedTuple):
    """按修订调用和候选树回查的单项结论，不包含角色说明。"""

    developer_call_id: PilotRunId
    call_id: PilotRunId
    candidate_tree: PilotCandidateTree
    defect_id: PilotCheckId
    outcome: PilotInvestigationOutcome


class PilotInvestigationReceipt(BaseModel):
    """自动返修签收后仅交原宿主保留的脱敏原件，禁止写入图或监测记录。"""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid", hide_input_in_errors=True)
    task_id: PilotRunId
    call_id: PilotRunId
    candidate_tree: PilotCandidateTree
    investigation: PilotInvestigation = Field(repr=False)


_RESULT = TypeAdapter(PilotInvestigationResult)


def _failed_ids(results: tuple[PilotTestResult, ...]) -> tuple[str, ...]:
    ids = tuple(item.check_id for item in results if item.outcome == "failed")
    if not ids or len(set(ids)) != len(ids):
        raise TaskConflictError("缺少本轮独测或前置断言的有效失败编号")
    return ids


def _audit_ids(
    db: sqlite3.Connection,
    task_id: str,
    previous: str,
    tree: str,
    test_call_id: str,
    audit_call_id: str | None = None,
) -> tuple[str, ...]:
    # 复用已签收的原树审查记录。工作区已修订，不能在新树上重新取原缺陷。
    review = _get_review(db, task_id, call_id=audit_call_id, test_call_id=test_call_id)
    if (
        review is None
        or review.run.developer_call_id != previous
        or review.run.candidate_tree != tree
        or review.state != "defects"
        or review.defect is None
    ):
        raise TaskConflictError("缺少原失败候选的已签收审查缺陷")
    return tuple(f"D{i}" for i, _ in enumerate(review.defect.items, 1))


def native_investigation_requirements(
    db: sqlite3.Connection, task_id: str, call_id: str
) -> tuple[str, tuple[str, ...]] | None:
    """原生返修派发与签收共用已认领的原轮证据，旧任务沿用原约定。"""
    from .pilot_repair import claimed_mixed_repair

    if not requires_scenarios(db, task_id):
        return None
    row = db.execute(
        "SELECT developer_call_id,candidate_tree,test_call_id,audit_call_id,results "
        "FROM pilot_repair_runs WHERE task_id=? AND repair_call_id=? AND state='claimed'",
        (task_id, call_id),
    ).fetchone()
    if not row:
        raise TaskConflictError("缺少本轮返修的原失败记录")
    previous, tree, test, audit, results = row
    if mixed := claimed_mixed_repair(db, task_id, call_id):
        return previous, mixed[1].defect_ids
    if audit is not None:
        return previous, _audit_ids(db, task_id, previous, tree, test, audit)
    return previous, _failed_ids(_RESULTS.validate_json(results, strict=True))


def sign_codex_investigation(
    db: sqlite3.Connection,
    task_id: str,
    previous: str | None,
    call_id: str,
    tree: str,
    investigation: PilotInvestigation | None,
) -> None:
    """在原调用的退回凭据或前置断言结果上核对本次直连修订。"""
    if previous is None or not requires_scenarios(db, task_id):
        if investigation is not None:
            raise ValueError("本次直连送验没有同类排查要求")
        return
    row = db.execute(
        "SELECT tree,returned,preflight FROM pilot_codex_candidates WHERE task_id=? AND call_id=?",
        (task_id, previous),
    ).fetchone()
    if not row or (row[1] is None and row[2] is None):
        raise TaskConflictError("缺少本次直连退回或前置断言失败记录")
    failed_tree, returned, preflight = row
    if returned is None:
        ids = _failed_ids(_RESULTS.validate_json(preflight, strict=True))
    else:
        test = PilotTesterSnapshot.model_validate_json(returned)
        run = test.run
        if (
            run.task_id != task_id
            or run.developer_call_id != previous
            or run.candidate_tree != failed_tree
            or test.state not in ("failed", "passed")
        ):
            raise TaskConflictError("直连退回凭据与本轮失败候选不符")
        if test.state == "failed":
            ids = _failed_ids(test.results or ())
        else:
            ids = _audit_ids(db, task_id, previous, failed_tree, run.call_id)
    sign_investigation(db, task_id, call_id, tree, (previous, ids), investigation)


def _rows(investigation: PilotInvestigation) -> tuple[tuple[str, str, bytes], ...]:
    return tuple((item.defect_id, item.outcome, _digest(item)) for item in investigation.items)


def sign_investigation(
    db: sqlite3.Connection,
    task_id: str,
    call_id: str,
    tree: str,
    required: tuple[str, tuple[str, ...]],
    investigation: PilotInvestigation | None,
) -> None:
    """仅在已核实候选及返修来源的签收事务内调用。"""
    if not isinstance(investigation, PilotInvestigation):
        raise ValueError("返修须提供本轮逐项同类排查回执")
    investigation = PilotInvestigation.model_validate(investigation)
    previous, ids = required
    if investigation.developer_call_id != previous:
        raise TaskConflictError("同类排查回执与原失败开发调用不符")
    if {item.defect_id for item in investigation.items} != set(ids):
        raise ValueError("同类排查回执须完整覆盖本轮缺陷编号，不得增减")
    for item in investigation.items:
        for text in (item.scope, item.evidence, item.action, item.verification):
            normalized = unicodedata.normalize("NFKC", text)
            if redact_source(normalized) != normalized or _UNSAFE_SUMMARY.search(normalized):
                raise ValueError("排查说明必须脱敏且完整")
    db.execute("""CREATE TABLE IF NOT EXISTS pilot_investigations (
        task_id TEXT NOT NULL REFERENCES pilot_submissions(task_id),
        developer_call_id TEXT NOT NULL, call_id TEXT NOT NULL, candidate_tree TEXT NOT NULL,
        defect_id TEXT NOT NULL, outcome TEXT NOT NULL, digest BLOB NOT NULL,
        PRIMARY KEY(task_id,call_id,defect_id)
    ) STRICT""")
    db.executemany(
        "INSERT INTO pilot_investigations VALUES (?,?,?,?,?,?,?)",
        ((task_id, previous, call_id, tree, *row) for row in _rows(investigation)),
    )


def _read_investigations(
    task_id: str, call_id: str | None, tree: str | None
) -> tuple[tuple[PilotInvestigationResult, bytes], ...]:
    require_pilot_host()
    with read_task_store() as db:
        if db is None or not has_recorded_submission(db, task_id, get_pilot_owner()):
            raise PermissionError("无法核实原返修任务归属")
        if not table_exists(db, "pilot_investigations"):
            return ()
        rows = db.execute(
            "SELECT developer_call_id,call_id,candidate_tree,defect_id,outcome,digest "
            "FROM pilot_investigations WHERE task_id=? AND (? IS NULL OR call_id=?) "
            "AND (? IS NULL OR candidate_tree=?) ORDER BY rowid",
            (task_id, call_id, call_id, tree, tree),
        ).fetchall()
    return tuple((_RESULT.validate_python(row[:5], strict=True), row[5]) for row in rows)


def find_pilot_investigations(
    *, task_id: str, call_id: str | None = None, tree: str | None = None
) -> tuple[PilotInvestigationResult, ...]:
    """原宿主按签收顺序查看每轮各项结论，可限定修订调用和候选树。"""
    return tuple(item for item, _ in _read_investigations(task_id, call_id, tree))


def matches_pilot_investigation(
    *, task_id: str, call_id: str, tree: str, investigation: PilotInvestigation
) -> bool:
    """原宿主按修订调用和候选树比对完整回执，既不返还正文也不推进任务。"""
    rows = _read_investigations(task_id, call_id, tree)
    investigation = PilotInvestigation.model_validate(investigation)
    expected = (investigation.developer_call_id, call_id, tree)
    if not rows or any(item[:3] != expected for item, _ in rows):
        return False
    return {(item.defect_id, item.outcome, digest) for item, digest in rows} == set(
        _rows(investigation)
    )


def confirmed_pilot_investigation(
    task_id: str, call_id: str, investigation: PilotInvestigation
) -> PilotInvestigationReceipt:
    """图退出后用已签收调用回查修订树，逐项比对当前角色提供的原件。"""
    rows = find_pilot_investigations(task_id=task_id, call_id=call_id)
    if not rows or not matches_pilot_investigation(
        task_id=task_id, call_id=call_id, tree=rows[0].candidate_tree, investigation=investigation
    ):
        raise TaskConflictError("无法核实本次返修的同类排查原件和签收候选")
    return PilotInvestigationReceipt(
        task_id=task_id,
        call_id=call_id,
        candidate_tree=rows[0].candidate_tree,
        investigation=investigation,
    )
