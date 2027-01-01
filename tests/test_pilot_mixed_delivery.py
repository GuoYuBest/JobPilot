"""A3 必须实际修订每个定位文件。签收后仍需完整独测、同树复审、交付。"""

import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
import test_pilot_developer as dev
import test_pilot_mixed_recovery as mixed
from test_pilot_mixed_binding import _audit, _claim, _retest, _submit
from test_pilot_mixed_recovery import developer_project as developer_project
from test_pilot_mixed_recovery import fixed_tests as fixed_tests
from test_pilot_mixed_recovery import pilot as pilot
from test_pilot_mixed_recovery import ready as ready
from test_pilot_mixed_recovery import roles as roles

from workbench.workflow import entry, pilot_test_checks
from workbench.workflow.pilot_developer import PilotDeveloperRun
from workbench.workflow.pilot_investigation import find_pilot_investigations
from workbench.workflow.pilot_review import claim_pilot_review, find_pilot_review
from workbench.workflow.pilot_state import read_pilot_state
from workbench.workflow.pilot_tester import PilotTesterRun
from workbench.workflow.task_store import TaskConflictError

_PASS = "A1,A2 | 两处边界及对应断言已核实"
_CODE, _TESTS, _PATHS = mixed._CODE, mixed._TESTS, mixed._PATHS


@pytest.fixture
def started(
    ready: PilotDeveloperRun, roles: tuple[Mock, Mock, Mock], pilot: Mock
) -> tuple[PilotDeveloperRun, PilotTesterRun]:
    state = mixed._blocked(ready, roles[2], mixed._DOUBLE)
    assert state.test and state.review and state.review.block_detail
    with pytest.raises(TaskConflictError):
        mixed._ask(state)
    pilot.assert_not_called()
    assert mixed._ask(state, mixed._BOTH) == mixed._APPROVE
    (record,) = entry.find_pilot_repair_history(task_id=ready.task_id)
    assert record.mixed and record.mixed.defect_ids == ("D1", "D2")
    assert record.mixed.verification.coverage == mixed._BOTH
    run = _claim(state.test.run)
    entry.record_pilot_developer_stage(run=run, status="started")
    return run, state.test.run


def _fix(root: Path, paths: tuple[str, ...]) -> None:
    for index, (code, test) in enumerate(zip(_CODE, _TESTS, strict=True)):
        if code in paths:
            condition = "n < 10" if index else "n > 0"
            (root / code).write_text(f"def accept(n): return {condition}\n", encoding="utf-8")
        if test in paths:
            with (root / test).open("a", encoding="utf-8") as file:
                file.write(f"def test_boundary(): assert not accept({index * 10})\n")


def _probe(root: Path, file: str) -> int:
    """在虚构仓库实际运行每个边界反例，独立于角色与信箱模拟。"""
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "TEMP", "TMP") if k in os.environ}
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-o",
            "pythonpath=.",
            file,
        ],
        cwd=root,
        capture_output=True,
        timeout=30,
        env=env | {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
    )
    assert (b"1 failed, 1 passed" if result.returncode else b"2 passed") in result.stdout
    return result.returncode


def _commit(root: Path) -> str:
    dev._git(root, "add", "--", *_PATHS)
    dev._git(root, "commit", "-m", "candidate")
    return dev._git(root, "rev-parse", "HEAD")


def test_h3_retest_original_manifest_review_and_deliver(
    started: tuple[PilotDeveloperRun, PilotTesterRun], developer_project: Path, fixed_tests: Mock
) -> None:
    run, original = started
    _fix(developer_project, _PATHS)
    for ids in ((), ("D1",)):
        with pytest.raises(ValueError, match="同类排查"):
            _submit(run, original, _PATHS, *ids)
    _submit(run, original, _PATHS, "D1", "D2")
    signed = read_pilot_state(run)
    assert signed.phase == "preflight" and not signed.test and not signed.review
    first, last = mixed._CHECKS
    for checks in (
        (first,),
        (first, replace(last, timeout_seconds=111)),
        (first, replace(last, targets=(_TESTS[0],))),
    ):
        with pytest.raises(mixed._REJECT):
            entry.claim_pilot_tester(
                developer_run=run,
                check_ids=tuple(c.check_id for c in checks),
                checks=checks,
                authorized=True,
                role_available=True,
            )
    test = _retest(run)
    assert test.candidate_tree == signed.candidate_tree != original.candidate_tree
    assert test.check_ids == original.check_ids and test.call_id != original.call_id
    assert [c.args[1] for c in fixed_tests.call_args_list] == [[f] for f in _TESTS] * 2
    rows = find_pilot_investigations(
        task_id=run.task_id, call_id=run.call_id, tree=test.candidate_tree
    )
    assert [(r.developer_call_id, r.defect_id) for r in rows] == [
        (original.developer_call_id, key) for key in ("D1", "D2")
    ]
    fresh = _audit(test, "passed", _PASS)
    assert (
        fresh.run.test_call_id == test.call_id and fresh.run.candidate_tree == test.candidate_tree
    )
    (archive,) = entry.find_pilot_repair_history(task_id=run.task_id)
    old = find_pilot_review(run.task_id, call_id=archive.audit_call_id)
    assert old and old.state == "blocked" and old.run.call_id != fresh.run.call_id
    dev._complete(run, _commit(developer_project))
    assert read_pilot_state(run).developer_status == "completed"


def test_t6_each_code_and_test_change_required(
    started: tuple[PilotDeveloperRun, PilotTesterRun], developer_project: Path
) -> None:
    run, original = started
    root = developer_project
    before = {f: (root / f).read_bytes() for f in _PATHS}
    for paths in (_TESTS, _CODE, (_CODE[0], _TESTS[0]), _CODE + _TESTS[:1], _CODE[:1] + _TESTS):
        _fix(root, paths)
        if paths == _TESTS:
            assert [_probe(root, f) for f in _TESTS] == [1, 1]
        with pytest.raises(TaskConflictError, match="同时修订"):
            _submit(run, original, paths, "D1", "D2")
        assert read_pilot_state(run).developer_status == "started"
        for path in paths:
            (root / path).write_bytes(before[path])
    _fix(root, _PATHS)
    target = root / _TESTS[1]
    complete = target.read_bytes()
    target.unlink()
    with pytest.raises(TaskConflictError, match="删测"):
        _submit(run, original, _PATHS, "D1", "D2")
    target.write_bytes(complete)
    assert [_probe(root, f) for f in _TESTS] == [0, 0]
    _submit(run, original, _PATHS, "D1", "D2")
    assert read_pilot_state(run).phase == "preflight"
    with pytest.raises(ValueError, match="独立测试"):
        dev._complete(run, _commit(root))


def _partial(run: PilotDeveloperRun) -> None:
    test = entry.claim_pilot_tester(
        developer_run=run,
        check_ids=("fixed", "other"),
        checks=mixed._CHECKS,
        authorized=True,
        role_available=True,
    )
    with pilot_test_checks.open_pilot_test_checks(
        test, mixed._CHECKS, sandbox_mailbox=True
    ) as session:
        entry.record_pilot_tester_stage(run=test, status="started")
        session.activate()
        assert pilot_test_checks.main((session.name, "fixed")) == 0
    results = [{"check_id": "fixed", "outcome": "passed"}]
    with pytest.raises(ValueError, match="批准检查"):
        entry.record_pilot_tester_stage(
            run=test,
            status="passed",
            execution_stopped=True,
            report_origin_verified=True,
            report=dev._test_report(test, results=results),
            verified_results=session.verified_results,
        )
    entry.record_pilot_tester_stage(
        run=test,
        status="blocked",
        execution_stopped=True,
        report_origin_verified=True,
        report=dev._test_report(test, status="blocked", results=results),
        verified_results=session.verified_results,
    )


@pytest.mark.parametrize("case", ["missing", "failed", "no_review", "defects", "passed"])
def test_t7_only_complete_retest_and_review_can_deliver(
    started: tuple[PilotDeveloperRun, PilotTesterRun], developer_project: Path, case: str
) -> None:
    run, original = started
    _fix(developer_project, _PATHS)
    _submit(run, original, _PATHS, "D1", "D2")
    if case == "missing":
        _partial(run)
    else:
        test = _retest(run, fails=case == "failed")
        if case == "defects":
            _audit(test, "defects", f"{_CODE[1]} | 不接受错误输入")
        elif case == "passed":
            _audit(test, "passed", _PASS)
    state = read_pilot_state(run)
    assert state.test and state.test.state == {"failed": "failed", "missing": "blocked"}.get(
        case, "passed"
    )
    assert (state.review.state if state.review else None) == (
        case if case in ("defects", "passed") else None
    )
    commit = _commit(developer_project)
    if case == "passed":
        dev._complete(run, commit)
    else:
        with pytest.raises((ValueError, TaskConflictError)):
            dev._complete(run, commit)
    assert read_pilot_state(run).developer_status == ("completed" if case == "passed" else "ready")


@pytest.mark.parametrize("reviewed", [False, True])
def test_t8_drift_after_test_or_review(
    started: tuple[PilotDeveloperRun, PilotTesterRun], developer_project: Path, reviewed: bool
) -> None:
    run, original = started
    _fix(developer_project, _PATHS)
    _submit(run, original, _PATHS, "D1", "D2")
    test = _retest(run)
    if reviewed:
        assert _audit(test, "passed", _PASS).state == "passed"
    (developer_project / _CODE[0]).write_text("def accept(n): return True\n", encoding="utf-8")
    if not reviewed:
        with pytest.raises(TaskConflictError):
            claim_pilot_review(test)
    commit = _commit(developer_project)
    with pytest.raises(ValueError, match="候选树"):
        dev._complete(run, commit)
    state = read_pilot_state(run)
    assert state.developer_status == "ready" and state.test and state.test.run == test
    assert bool(state.review) == reviewed
