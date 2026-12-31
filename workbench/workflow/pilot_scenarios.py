"""同号场景签收。正文仅在宿主与当前角色间传递。"""

import hashlib
import json
import re
import sqlite3
from collections.abc import Sequence
from typing import TYPE_CHECKING, NamedTuple

from pydantic import TypeAdapter, ValidationError

from workbench.agents.pilot_scenarios import (
    PilotAssertion,
    PilotPage,
    PilotScenario,
    PilotScenarioMatrix,
    PilotTarget,
)
from workbench.agents.pilot_tester import PilotCheckIds
from workbench.tools.check_tools import normalize_test_target
from workbench.tools.tool_scope import ToolError

from .pilot_submissions import _digest, requires_scenarios, requires_targets
from .task_store import TaskConflictError, table_exists

if TYPE_CHECKING:
    from .pilot_test_checks import PilotApprovedCheck


class _Row(NamedTuple):
    criterion: str
    kind: str
    origin: str
    check_id: str
    digest: str


_TARGETS = TypeAdapter(tuple[PilotTarget, ...])
_CHECK_IDS = TypeAdapter(PilotCheckIds)
_FRONTEND_TEST = re.compile(r"workbench/monitor/frontend/src/[a-zA-Z0-9_.-]+\.test\.ts")


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _seal_assertion(item: PilotAssertion) -> PilotAssertion:
    return item.model_copy(
        update={"expected": _hash(item.expected), "version": _hash(item.version)}
    )


def _check_location(
    locations: dict[tuple[str, int], tuple[str, str]], item: PilotAssertion
) -> None:
    from .pilot_acceptance import AcceptanceCoverageError

    if item.line:
        claim = (item.version, item.expected)
        path = item.test.partition("::")[0].casefold()
        if locations.setdefault((path, item.line), claim) != claim:
            raise AcceptanceCoverageError(f"{item.criterion} 同一位置的版本或断言冲突")


def bind_artifact(
    versions: dict[tuple[str, str], str], version: str, page: PilotPage, artifact: str
) -> bool:
    """跨验收项核对同版本同入口的产物，隔离预览独立验证。"""
    if page.layer == "preview" or artifact == "candidate":
        return True
    return versions.setdefault((version, page.entry), artifact) == artifact


def verify_targets(
    matrix: PilotScenarioMatrix, acceptance: tuple[str, ...], allowed_paths: tuple[str, ...]
) -> tuple[PilotTarget, ...]:
    """原宿主核对源码语义。开工冻结任务、预期、反例和每条实际测试定位的对应关系。"""
    from .pilot_developer import _ROOT

    labels = tuple(f"A{i + 1}" for i in range(len(acceptance)))
    if tuple(target.criterion for target in matrix.targets) != labels:
        raise ValueError("须按原验收项逐项声明验证目标：" + "、".join(labels))
    targets = []
    slots = set()
    locations: dict[tuple[str, int], tuple[str, str]] = {}
    pins: dict[tuple[str, str], str] = {}
    operations: dict[str, str] = {}
    for target, original in zip(matrix.targets, acceptance, strict=True):
        label = target.criterion
        if target.acceptance != original or target.expected == target.counterexample:
            raise ValueError(f"{label} 原验收项或反例不符")
        normal = {
            case.expected
            for case in matrix.cases
            if case.criterion == label and case.kind == "normal"
        }
        if normal and target.expected not in normal:
            raise ValueError(f"{label} 验收预期与正常场景冲突")
        for item in target.checks:
            key = (label, item.check_id)
            if item.criterion != label or key in slots:
                raise ValueError(f"{label} 断言关联重复或错项")
            slots.add(key)
            if item.version != target.version:
                raise ValueError(f"{label} 测试版本与验证目标冲突")
            if item.expected != target.expected:
                raise ValueError(f"{label} 用例断言与验收预期冲突")
            _check_location(locations, item)
            operation = "frontend_tests" if _FRONTEND_TEST.fullmatch(item.test) else "pytest"
            if operations.setdefault(item.check_id, operation) != operation:
                raise ValueError(f"{label} 同一编号的检查类型冲突")
            if operation == "pytest":
                try:
                    canonical = normalize_test_target(_ROOT, item.test)
                except ToolError:
                    raise ValueError(f"{label} 行为测试定位无效") from None
                if canonical != item.test or not canonical.partition("::")[0].endswith(".py"):
                    raise ValueError(f"{label} 须定位到规范的测试文件或用例")
            if item.line is None and item.test.partition("::")[0] not in allowed_paths:
                raise ValueError(f"{label} 新增用例文件不在授权写入范围")
        if len({(p.layer, p.entry) for p in target.pages}) != len(target.pages):
            raise ValueError(f"{label} 页面目标重复")
        for page in target.pages:
            if not bind_artifact(pins, target.version, page, page.artifact):
                raise ValueError(f"{label} 同一入口的构建版本与服务版本冲突")
        targets.append(
            target.model_copy(
                update={
                    "acceptance": _hash(original),
                    "expected": _hash(target.expected),
                    "version": _hash(target.version),
                    "counterexample": _hash(target.counterexample),
                    "checks": tuple(_seal_assertion(item) for item in target.checks),
                }
            )
        )
    try:
        _CHECK_IDS.validate_python(tuple(operations), strict=True)
    except ValidationError:
        raise ValueError("全表唯一检查数量超过独测上限") from None
    for case, key_id in zip(matrix.rows(), matrix.check_ids, strict=True):
        if (case.criterion, key_id) not in slots:
            raise ValueError(f"{case.criterion} 缺少场景检查的断言定位")
    return tuple(targets)


def check_assertions(
    targets: tuple[PilotTarget, ...],
    checks: Sequence["PilotApprovedCheck"],
    links: dict[str, list[str]],
) -> None:
    from .pilot_acceptance import AcceptanceCoverageError

    planned = {(a.criterion, a.check_id): a for target in targets for a in target.checks}
    locations: dict[tuple[str, int], tuple[str, str]] = {}
    for check in checks:
        expected = {
            label
            for label, ids in links.items()
            if check.check_id in ids and check.operation in ("pytest", "frontend_tests") and targets
        }
        for assertion in check.assertions:
            if not isinstance(assertion, PilotAssertion):
                raise AcceptanceCoverageError("宿主须重交实际用例断言")
            actual = PilotAssertion.model_validate(assertion)
            label = actual.criterion
            plan = planned.pop((label, check.check_id), None)
            if not plan or not actual.line or label not in expected:
                raise AcceptanceCoverageError(f"{label} 缺少已核实的实际断言或检查不符")
            _check_location(locations, actual)
            expected.remove(label)
            if _seal_assertion(actual) != plan.model_copy(
                update={"line": plan.line or actual.line}
            ):
                raise AcceptanceCoverageError(f"{label} 实际断言与开工目标不符")
            if _FRONTEND_TEST.fullmatch(plan.test):
                if check.operation != "frontend_tests" or check.targets:
                    raise AcceptanceCoverageError(f"{label} 前端行为检查不符")
            elif check.operation != "pytest" or plan.test not in check.targets:
                raise AcceptanceCoverageError(f"{label} pytest 行为检查范围不符")
        if expected:
            raise AcceptanceCoverageError("缺少行为测试断言：" + "、".join(sorted(expected)))
    if planned:
        raise AcceptanceCoverageError(
            "缺少已批准的目标检查：" + "、".join(sorted({p[0] for p in planned}))
        )


def _seal(task_id: str, digest: bytes, rows: str) -> bytes:
    return hashlib.sha256(task_id.encode() + digest + rows.encode()).digest()


def save_scenarios(
    db: sqlite3.Connection,
    task_id: str,
    matrix: PilotScenarioMatrix | None,
    acceptance: tuple[str, ...],
    allowed_paths: tuple[str, ...],
) -> None:
    from .pilot_design import verify_design

    if matrix is None:
        if requires_scenarios(db, task_id) or requires_targets(db, task_id):
            raise ValueError("缺少开工验收矩阵和已选独立异常场景")
        return
    matrix = PilotScenarioMatrix.model_validate(matrix)
    matrix.verify_coverage(task_id, len(acceptance))
    verify_design(db, matrix.design)
    origins = [f"H{i + 1}" for i in range(len(matrix.cases))] + [f"T{i}" for i in matrix.selected]
    records = [
        _Row(case.criterion, case.kind, origin, key, _digest(case).hex())
        for case, origin, key in zip(matrix.rows(), origins, matrix.check_ids, strict=True)
    ]
    rows = json.dumps(records)
    if requires_targets(db, task_id) or matrix.targets:
        targets = verify_targets(matrix, acceptance, allowed_paths)
        rows = json.dumps({"cases": records, "targets": _TARGETS.dump_python(targets, mode="json")})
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


def _read_plan(
    db: sqlite3.Connection, task_id: str
) -> tuple[bytes | None, list[_Row], tuple[PilotTarget, ...]]:
    record = (
        db.execute(
            "SELECT digest,cases,seal,design_digest FROM pilot_scenario_matrices WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if table_exists(db, "pilot_scenario_matrices")
        else None
    )
    if record is None:
        if requires_scenarios(db, task_id) or requires_targets(db, task_id):
            raise TaskConflictError("无法核实原开工场景")
        return None, [], ()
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
    data = json.loads(rows)
    targets: tuple[PilotTarget, ...] = ()
    if isinstance(data, dict):
        targets = _TARGETS.validate_json(json.dumps(data["targets"]))
        data = data["cases"]
    if not targets and requires_targets(db, task_id):
        raise TaskConflictError("缺少本次开工验收目标")
    return digest, [_Row(*case) for case in data], targets


def verify_scenarios(
    db: sqlite3.Connection, task_id: str, matrix: PilotScenarioMatrix | None
) -> None:
    expected, _, _ = _read_plan(db, task_id)
    if expected != (_digest(matrix) if matrix is not None else None):
        raise TaskConflictError("送验须保留原开工场景")


def scenario_rows(db: sqlite3.Connection, task_id: str) -> list[_Row]:
    return _read_plan(db, task_id)[1]


def scenario_targets(db: sqlite3.Connection, task_id: str) -> tuple[PilotTarget, ...]:
    return _read_plan(db, task_id)[2]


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
