"""同号场景签收。正文仅在宿主与当前角色间传递。"""

import hashlib
import json
import sqlite3
from collections.abc import Sequence
from typing import TYPE_CHECKING, NamedTuple

from workbench.agents.pilot_scenarios import PilotScenario, PilotScenarioMatrix

from .pilot_submissions import _digest, requires_scenarios
from .task_store import TaskConflictError, table_exists

if TYPE_CHECKING:
    from .pilot_test_checks import PilotApprovedCheck


class _Row(NamedTuple):
    criterion: str
    kind: str
    origin: str
    check_id: str
    digest: str


def _seal(task_id: str, digest: bytes, rows: str) -> bytes:
    return hashlib.sha256(task_id.encode() + digest + rows.encode()).digest()


def save_scenarios(
    db: sqlite3.Connection, task_id: str, matrix: PilotScenarioMatrix | None, count: int
) -> None:
    from .pilot_design import verify_design

    if matrix is None:
        if requires_scenarios(db, task_id):
            raise ValueError("缺少开工验收矩阵和已选独立异常场景")
        return
    matrix.verify_coverage(task_id, count)
    verify_design(db, matrix.design)
    origins = [f"H{i + 1}" for i in range(len(matrix.cases))] + [f"T{i}" for i in matrix.selected]
    rows = json.dumps(
        [
            _Row(case.criterion, case.kind, origin, key, _digest(case).hex())
            for case, origin, key in zip(matrix.rows(), origins, matrix.check_ids, strict=True)
        ]
    )
    digest = _digest(matrix)
    db.execute("""CREATE TABLE IF NOT EXISTS pilot_scenario_matrices (
        task_id TEXT PRIMARY KEY REFERENCES pilot_developer_runs(task_id),
        digest BLOB NOT NULL, cases TEXT NOT NULL, seal BLOB NOT NULL,
        design_digest BLOB NOT NULL
    ) STRICT""")
    db.execute(
        "INSERT INTO pilot_scenario_matrices VALUES (?,?,?,?,?)",
        (task_id, digest, rows, _seal(task_id, digest, rows), _digest(matrix.design)),
    )


def _read_plan(db: sqlite3.Connection, task_id: str) -> tuple[bytes | None, list[_Row]]:
    record = (
        db.execute(
            "SELECT digest,cases,seal,design_digest FROM pilot_scenario_matrices WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if table_exists(db, "pilot_scenario_matrices")
        else None
    )
    if record is None:
        if requires_scenarios(db, task_id):
            raise TaskConflictError("无法核实原开工场景")
        return None, []
    digest, rows, seal, source = record
    if (
        seal != _seal(task_id, digest, rows)
        or not table_exists(db, "pilot_scenario_designs")
        or db.execute(
            "SELECT digest FROM pilot_scenario_designs WHERE task_id=? AND state='signed'",
            (task_id,),
        ).fetchone()
        != (source,)
    ):
        raise TaskConflictError("开工场景与原签收不符")
    return digest, [_Row(*case) for case in json.loads(rows)]


def verify_scenarios(
    db: sqlite3.Connection, task_id: str, matrix: PilotScenarioMatrix | None
) -> None:
    expected, _ = _read_plan(db, task_id)
    if expected != (_digest(matrix) if matrix is not None else None):
        raise TaskConflictError("送验须保留原开工场景")


def scenario_rows(db: sqlite3.Connection, task_id: str) -> list[_Row]:
    return _read_plan(db, task_id)[1]


def check_scenarios(
    rows: Sequence[_Row], checks: Sequence["PilotApprovedCheck"], links: dict[str, list[str]]
) -> None:
    from .pilot_acceptance import AcceptanceCoverageError

    pending = {(row.check_id, row.digest): row for row in rows}
    for check in checks:
        if not isinstance(check.scenarios, tuple):
            raise AcceptanceCoverageError("场景须逐行核对")
        for case in check.scenarios:
            if not isinstance(case, PilotScenario) or check.operation not in (
                "pytest",
                "frontend_tests",
            ):
                raise AcceptanceCoverageError("验收场景只能关联行为测试")
            row = pending.pop((check.check_id, _digest(case).hex()), None)
            if row is None or check.check_id not in links.get(row.criterion, ()):
                raise AcceptanceCoverageError("场景与原验收项或行为检查不符")
    if pending:
        missing = "、".join(row.origin for row in pending.values())
        raise AcceptanceCoverageError(f"缺少已核准的场景测试：{missing}")
