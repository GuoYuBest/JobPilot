"""开工与送验沿用同一验收来源、版本及实际断言。"""

import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest
import test_pilot_developer as dev
from test_pilot_lifecycle import _CHECKS, _TASK, _behavior_check, _query, _submit
from test_pilot_lifecycle import approved as approved
from test_pilot_lifecycle import developer_project as developer_project
from test_pilot_lifecycle import developing as developing
from test_pilot_lifecycle import pilot as pilot
from test_pilot_lifecycle import roles as roles
from test_pilot_scenarios import _start_development

from workbench.agents.pilot_scenarios import PilotTarget
from workbench.workflow import entry
from workbench.workflow.pilot_acceptance import AcceptanceCoverageError, check_coverage
from workbench.workflow.pilot_lifecycle import Development
from workbench.workflow.pilot_scenarios import check_assertions, scenario_targets, verify_targets
from workbench.workflow.pilot_submissions import (
    requires_scenarios,
    requires_targets,
    reserve_pilot_submission,
)
from workbench.workflow.pilot_test_checks import PilotApprovedCheck, _check_manifest
from workbench.workflow.task_store import lock_task_store, table_exists


def _with_targets(approved: Development, *targets: PilotTarget) -> Development:
    matrix = approved.handoff.matrix
    assert matrix
    handoff = approved.handoff.model_copy(
        update={"matrix": matrix.model_copy(update={"targets": targets})}
    )
    return replace(approved, handoff=handoff)


@pytest.mark.parametrize("native", [True, False])
def test_targets_required_before_claim(
    approved: Development, developer_project: Path, native: bool
) -> None:
    matrix = approved.handoff.matrix
    assert matrix
    (target,) = matrix.targets
    (item,) = target.checks
    for targets, error in (
        ((), "A1"),
        ((target, target), "A1"),
        ((target.model_copy(update={"acceptance": "其他要求"}),), "原验收"),
        ((target.model_copy(update={"counterexample": target.expected}),), "反例"),
        ((target.model_copy(update={"expected": "另一个结果"}),), "正常场景"),
        ((target.model_copy(update={"checks": (item, item)}),), "重复"),
    ):
        with pytest.raises(ValueError, match=error):
            _start_development(_with_targets(approved, *targets), native=native, authorized=True)
    for change, error in (
        ({"version": "v2"}, "版本"),
        ({"expected": target.counterexample}, "预期"),
        ({"criterion": "A2"}, "错项"),
        ({"check_id": "other"}, "场景检查"),
        ({"line": None}, "授权"),
        ({"test": "tests/../tests/test_example.py"}, "规范|定位"),
        ({"test": "workbench/monitor/frontend/src/nested/row.test.ts"}, "定位"),
        ({"test": "workbench/monitor/frontend/src/row.ts"}, "定位"),
    ):
        changed = target.model_copy(update={"checks": (item.model_copy(update=change),)})
        with pytest.raises(ValueError, match=error):
            _start_development(_with_targets(approved, changed), native=native, authorized=True)
    assert _query().phase == "approved" and entry.find_pilot_developer_run(task_id=_TASK) is None
    assert (developer_project / dev._PATH).read_text("utf-8") == "before"
    with lock_task_store() as db:
        for table in ("pilot_scenario_matrices", "pilot_acceptance", "workspace_writers"):
            if table_exists(db, table):
                assert not db.execute(f"SELECT 1 FROM {table}").fetchone()
    _start_development(approved, native=native, authorized=True)
    with lock_task_store() as db:
        (stored,) = scenario_targets(db, _TASK)
        assert stored.checks[0].test == item.test
        assert stored.expected == hashlib.sha256(target.expected.encode()).hexdigest()


def test_check_ids_shared_across_targets(approved: Development) -> None:
    matrix = approved.handoff.matrix
    assert matrix
    (first,) = matrix.targets
    (item,) = first.checks
    shared = item.model_copy(update={"criterion": "A2"})
    second = first.model_copy(update={"criterion": "A2", "acceptance": "检查更新后的内容"})
    acceptance = (first.acceptance, second.acceptance)
    paths = approved.handoff.allowed_paths
    frontend = shared.model_copy(update={"test": "workbench/monitor/frontend/src/row.test.ts"})
    mixed = second.model_copy(update={"checks": (frontend,)})
    with pytest.raises(ValueError, match="检查类型"):
        verify_targets(matrix.model_copy(update={"targets": (first, mixed)}), acceptance, paths)

    # 两项共 33 条断言，复用同一编号时恰好 32 个检查，拆开后超限。
    extras = tuple(item.model_copy(update={"check_id": f"extra{i}"}) for i in range(31))
    full = first.model_copy(update={"checks": (item, *extras)})
    valid = second.model_copy(update={"checks": (shared,)})
    verified = verify_targets(
        matrix.model_copy(update={"targets": (full, valid)}), acceptance, paths
    )
    assert tuple(len(target.checks) for target in verified) == (32, 1)
    extra = shared.model_copy(update={"check_id": "extra31"})
    overflow = second.model_copy(update={"checks": (extra,)})
    with pytest.raises(ValueError, match="检查数量"):
        verify_targets(matrix.model_copy(update={"targets": (full, overflow)}), acceptance, paths)


def test_one_assertion_cannot_prove_opposite_results(approved: Development) -> None:
    matrix = approved.handoff.matrix
    assert matrix
    (first,) = matrix.targets
    assertion = first.checks[0].model_copy(update={"criterion": "A2"})
    second = first.model_copy(
        update={"criterion": "A2", "acceptance": "检查更新后的内容", "checks": (assertion,)}
    )
    acceptance = (first.acceptance, second.acceptance)
    paths = approved.handoff.allowed_paths
    verify_targets(matrix.model_copy(update={"targets": (first, second)}), acceptance, paths)
    alias = assertion.model_copy(update={"test": "tests/test_Example.py", "version": "v2"})
    changed = second.model_copy(update={"version": alias.version, "checks": (alias,)})
    with pytest.raises(ValueError, match="冲突"):
        verify_targets(matrix.model_copy(update={"targets": (first, changed)}), acceptance, paths)
    opposite = assertion.model_copy(update={"expected": first.counterexample})
    reversed_target = second.model_copy(
        update={
            "expected": first.counterexample,
            "counterexample": first.expected,
            "checks": (opposite,),
        }
    )
    with pytest.raises(ValueError, match="冲突"):
        verify_targets(
            matrix.model_copy(update={"targets": (first, reversed_target)}), acceptance, paths
        )

    # 开工时 A2 尚未写入。即使改用节点名，送验时也不能借 A1 同一行证明相反结果。
    node = opposite.model_copy(update={"test": opposite.test + "::test_save", "line": None})
    pending = reversed_target.model_copy(update={"checks": (node,)})
    targets = verify_targets(
        matrix.model_copy(update={"targets": (first, pending)}),
        acceptance,
        (*paths, assertion.test),
    )
    links = {"A1": ["fixed"], "A2": ["fixed"]}

    def submit(line: int) -> None:
        check = replace(
            _CHECKS[0],
            acceptance=acceptance,
            targets=(assertion.test, node.test),
            assertions=(*first.checks, node.model_copy(update={"line": line})),
        )
        check_assertions(targets, (check,), links)

    submit(2)
    with pytest.raises(AcceptanceCoverageError, match="冲突"):
        submit(1)


def test_submission_requires_original_assertions_and_checks(developing: Development) -> None:
    _submit(developing)
    (check,) = _CHECKS
    (item,) = check.assertions
    extra = replace(check, check_id="extra", scenarios=(), assertions=())
    with lock_task_store() as db:
        for invalid in (
            replace(check, assertions=()),
            replace(check, assertions=(item, item)),
            replace(check, assertions=(item.model_copy(update={"line": 2}),)),
            replace(check, assertions=(item.model_copy(update={"version": "v2"}),)),
            replace(check, assertions=(item.model_copy(update={"expected": "相反结果"}),)),
            replace(check, operation="frontend_tests", targets=()),
            replace(check, targets=("tests/test_other.py",)),
        ):
            with pytest.raises(AcceptanceCoverageError):
                check_coverage(db, _TASK, (invalid,))
        for assertions in ((), (item.model_copy(update={"check_id": extra.check_id}),)):
            with pytest.raises(AcceptanceCoverageError):
                check_coverage(db, _TASK, (check, replace(extra, assertions=assertions)))
        assert check_coverage(db, _TASK, _CHECKS) == {"A1": ["fixed"]}


@pytest.mark.parametrize(
    ("added", "other_test"),
    [
        (
            _behavior_check("tests/test_added.py::test_save", check_id="added"),
            "tests/test_added.py::test_other",
        ),
        (
            _behavior_check(
                "workbench/monitor/frontend/src/row.test.ts",
                check_id="added",
                operation="frontend_tests",
            ),
            "workbench/monitor/frontend/src/list.test.ts",
        ),
    ],
    ids=["pytest", "frontend_tests"],
)
def test_planned_test_requires_actual_line(
    approved: Development, added: PilotApprovedCheck, other_test: str
) -> None:
    matrix = approved.handoff.matrix
    assert matrix
    (target,) = matrix.targets
    planned = added.assertions[0].model_copy(update={"line": None})
    changed = target.model_copy(update={"checks": (*target.checks, planned)})
    pending = _with_targets(approved, changed)
    with pytest.raises(ValueError, match="授权"):
        _start_development(pending, native=False, authorized=True)
    assert _query().phase == "approved" and entry.find_pilot_developer_run(task_id=_TASK) is None
    paths = (*pending.handoff.allowed_paths, planned.test.partition("::")[0])
    handoff = pending.handoff.model_copy(update={"allowed_paths": paths})
    _start_development(replace(pending, handoff=handoff), native=False, authorized=True)
    (check,) = _CHECKS
    with lock_task_store() as db:
        with pytest.raises(AcceptanceCoverageError):
            check_coverage(db, _TASK, (check,))
        for line in (None, 0, True):
            incomplete = replace(added, assertions=(planned.model_copy(update={"line": line}),))
            with pytest.raises(ValueError):
                check_coverage(db, _TASK, (check, incomplete))
        other = added.assertions[0].model_copy(update={"test": other_test})
        moved = replace(added, targets=(other.test,) if added.targets else (), assertions=(other,))
        with pytest.raises(AcceptanceCoverageError):
            check_coverage(db, _TASK, (check, moved))
        assert check_coverage(db, _TASK, (check, added)) == {"A1": ["fixed", "added"]}


def test_upgrade_keeps_legacy_matrix_and_manifest(approved: Development) -> None:
    legacy = _with_targets(approved)
    matrix = legacy.handoff.matrix
    assert matrix
    original_json = matrix.model_dump_json(exclude={"targets"})
    assert matrix.model_dump_json() == original_json
    with lock_task_store() as db, db:
        db.execute("ALTER TABLE pilot_submissions DROP COLUMN targets_required")
        assert requires_scenarios(db, _TASK) and not requires_targets(db, _TASK)
    new_task = "f" * 32
    assert reserve_pilot_submission(dev._OWNER, "1" * 32, new_task) is None
    _start_development(legacy, native=False, authorized=True)
    with lock_task_store() as db:
        assert requires_targets(db, new_task)
        assert requires_scenarios(db, _TASK) and not requires_targets(db, _TASK)
        assert not scenario_targets(db, _TASK)
        digest, rows = db.execute(
            "SELECT digest,cases FROM pilot_scenario_matrices WHERE task_id=?", (_TASK,)
        ).fetchone()
        assert digest == hashlib.sha256(original_json.encode()).digest()
        assert isinstance(json.loads(rows), list)
        check = replace(_CHECKS[0], assertions=())
        assert check_coverage(db, _TASK, (check,)) == {"A1": ["fixed"]}
        with pytest.raises(AcceptanceCoverageError):
            check_coverage(db, _TASK, _CHECKS)
    original = (
        ([(check.check_id, check.operation, check.targets)], [check.acceptance]),
        [[case.model_dump() for case in check.scenarios]],
    )
    payload = json.dumps(original, separators=(",", ":")).encode()
    assert _check_manifest((check,)) == hashlib.sha256(payload).digest() != _check_manifest(_CHECKS)
