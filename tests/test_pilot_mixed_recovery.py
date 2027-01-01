"""A1 仅原宿主显式核实的混合初审可以进入同号返修。"""

import json
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import test_pilot_developer as dev
import test_pilot_lifecycle as flow
from test_pilot_coverage_revision import _OTHER, _verify
from test_pilot_coverage_revision import fixed_tests as fixed_tests
from test_pilot_lifecycle import developer_project as developer_project
from test_pilot_lifecycle import roles as roles
from test_pilot_mixed_review import _mixed
from test_pilot_repair import _REPAIR, _ready_repair
from test_pilot_review_detail import _reply
from test_pilot_workflow import _TARGET

from workbench.agents.pilot import PilotDecision
from workbench.workflow import entry
from workbench.workflow.pilot_coverage import claim_coverage_revision
from workbench.workflow.pilot_developer import PilotDeveloperRun
from workbench.workflow.pilot_lifecycle import Development, ManagerReturn
from workbench.workflow.pilot_review import PilotReviewSnapshot, find_pilot_review
from workbench.workflow.pilot_state import PilotState
from workbench.workflow.pilot_supplement import CoverageGap, CoverageReview, record_review_note
from workbench.workflow.pilot_test_checks import PilotApprovedCheck
from workbench.workflow.task_store import TaskConflictError, lock_task_store

_TASK = flow._TASK
_APPROVE = _REPAIR.model_copy(update={"task_id": _TASK})
_CODE = ("backend/lower.py", "backend/upper.py")
_TESTS = (_TARGET, _OTHER)
_EXTRA_TESTS = {
    "test_as_defect": "tests/test_extra.py",
    "frontend_test_as_defect": "workbench/monitor/frontend/src/extra.test.ts",
}
_PATHS = _CODE + _TESTS
_ACCEPT = ("下界不含零", "上界不含十")
_FIRST = {"criterion": "A1", "path": _CODE[0], "summary": "第1行错误接受零"}
_SECOND = {"criterion": "A2", "path": _CODE[1], "summary": "第1行错误接受十"}
_GAP = {"criterion": "A2", "reason": "missing_test"}
_STANDARD = _mixed(_FIRST, _GAP)
_DOUBLE = _mixed(_FIRST | {"reason": "missing_test"}, _SECOND | _GAP)
_REJECT = (TaskConflictError, ValueError, PermissionError)


def _coverage(*gaps: tuple[str, str]) -> CoverageReview:
    return CoverageReview(
        reference="3" * 64,
        gaps=tuple(
            CoverageGap(criterion=key, scenario=scenario, action="change_test")
            for key, scenario in gaps
        ),
    )


_NOTE = _coverage(("A2", "T2"), ("A2", "H4"))
_BOTH = _coverage(("A1", "T1"), ("A2", "T2"))


def _check(index: int) -> PilotApprovedCheck:
    criterion = f"A{index + 1}"
    original = flow._behavior_check(_TESTS[index], check_id=("fixed", "other")[index])
    cases = tuple(
        case.model_copy(
            update={
                "criterion": criterion,
                "when": f"{criterion} 输入{n}",
                "action": "判断区间",
                "expected": expected,
            }
        )
        for case, n, expected in zip(
            flow._CASES,
            (5, 9 if index else 1, 10 if index else 0),
            ("接受", "接受", "拒绝"),
            strict=True,
        )
    )
    assertion = original.assertions[0].model_copy(
        update={"criterion": criterion, "expected": "接受", "line": 2}
    )
    return replace(original, acceptance=(_ACCEPT[index],), scenarios=cases, assertions=(assertion,))


_CHECKS = (_check(0), _check(1))


def _prepare(
    root: Path, *, native: bool = True, allow_last: bool = True, extra_test: str | None = None
) -> PilotDeveloperRun:
    (root / ".git/info/exclude").write_text("/output/tests/*\n", encoding="utf-8")
    for code, test in zip(_CODE, _TESTS, strict=True):
        (root / test).write_text(
            f"from {code[:-3].replace('/', '.')} import accept\n"
            "def test_inside(): assert accept(5)\n",
            encoding="utf-8",
        )
    dev._git(root, "add", "--", *_TESTS)
    dev._git(root, "commit", "-m", "approved tests")
    report = json.dumps(json.loads(flow._REPORT) | {"acceptance": _ACCEPT})
    with patch.object(entry, "_invoke_pilot", side_effect=(flow._DISPATCH, flow._APPROVAL)):
        flow._advance(event=flow._PLAN)
        flow._advance(event=ManagerReturn(flow._PLAN.text, flow._DISPATCH, report))
    handoff = flow._designed_handoff(
        report, failures=tuple(check.scenarios[2] for check in _CHECKS)
    )
    matrix = handoff.matrix
    assert matrix
    targets = tuple(
        matrix.targets[0].model_copy(
            update={
                "criterion": check.assertions[0].criterion,
                "acceptance": check.acceptance[0],
                "checks": check.assertions,
                "expected": "接受",
                "counterexample": "拒绝",
            }
        )
        for check in _CHECKS
    )
    matrix = matrix.model_copy(
        update={
            "cases": tuple(c for check in _CHECKS for c in check.scenarios[:2]),
            "selected": (1, 2),
            "targets": targets,
            "check_ids": ("fixed", "fixed", "other", "other", "fixed", "other"),
        }
    )
    paths: tuple[str, ...] = _PATHS if allow_last else _PATHS[:-1]
    if extra_test:
        paths += (extra_test,)
    handoff = handoff.model_copy(
        update={"acceptance": _ACCEPT, "matrix": matrix, "allowed_paths": paths}
    )
    development = Development(flow._APPROVAL, report, handoff)
    if native:
        run = entry.claim_pilot_developer(
            decision=flow._APPROVAL,
            manager_report=report,
            handoff=handoff,
            allowed_paths=paths,
            authorized=True,
            role_available=True,
        )
        entry.record_pilot_developer_stage(run=run, status="started")
    else:
        flow._advance(event=development)
    for code, condition in zip(_CODE, ("n >= 0", "n <= 10"), strict=True):
        (root / code).write_text(f"def accept(n): return {condition}\n", encoding="utf-8")
    if not native:
        return flow._submit(development)
    if extra_test:
        target = root / extra_test
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            "def test_extra(): assert True\n"
            if target.suffix == ".py"
            else "test('extra', () => {});\n",
            encoding="utf-8",
        )
    _ready_repair(run, (*_CODE, extra_test) if extra_test else _CODE)
    return run


def _blocked(
    run: PilotDeveloperRun, reviewer: Mock, summary: str = _STANDARD, *, native: bool = True
) -> PilotState:
    reviewer.side_effect = _reply(summary)
    state = _verify(run, native, _CHECKS)
    assert state.review and state.review.state == "blocked" and state.review.block_detail
    assert (
        state.review.block_detail.category == "mixed"
        and state.test
        and state.test.state == "passed"
    )
    assert state.recovery == "manual_check"
    return state


@pytest.fixture
def ready(developer_project: Path, fixed_tests: Mock) -> PilotDeveloperRun:
    return _prepare(developer_project)


@pytest.fixture
def pilot(monkeypatch: pytest.MonkeyPatch, roles: tuple[Mock, Mock, Mock]) -> Mock:
    invoke = Mock(return_value=_APPROVE)
    monkeypatch.setattr(entry, "_invoke_pilot", invoke)
    return invoke


def _ask(
    state: PilotState,
    coverage: CoverageReview = _NOTE,
    *,
    verified: bool = True,
    review: PilotReviewSnapshot | None = None,
    authorized: bool = True,
    stopped: bool = True,
) -> PilotDecision:
    assert state.test and state.review
    return entry.review_pilot_mixed_repair(
        test_run=state.test.run,
        review=review or state.review,
        coverage=coverage,
        expected_assertions=_expected(coverage),
        originals_verified=verified,
        authorized=authorized,
        execution_stopped=stopped,
    )


def test_h1_mixed_material_preserves_each_gap(
    ready: PilotDeveloperRun,
    roles: tuple[Mock, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    state = _blocked(ready, roles[2])
    assert state.review
    monkeypatch.setattr(entry, "_invoke_pilot", _PILOT)
    monkeypatch.setattr(entry, "agent_session", Mock(return_value=nullcontext()))
    monkeypatch.setattr(entry, "get_agent", Mock(return_value=object()))
    invoke = Mock(return_value=_APPROVE.model_dump_json())
    monkeypatch.setattr(entry, "invoke_role", invoke)
    assert _ask(state) == _APPROVE
    invoke.assert_called_once()
    material = invoke.call_args.kwargs["material"]["repair_review"]
    assert invoke.call_args.kwargs["request_id"] == _TASK
    assert material["audit_call_id"] == state.review.run.call_id
    assert material["defects"] == [_FIRST | {"defect_id": "D1"}]
    assert material["missing_tests"] == [
        {"criterion": "A2", "scenario": origin, "check_id": "other", "test": _OTHER}
        for origin in ("T2", "H4")
    ]
    assert find_pilot_review(_TASK) == state.review and state.review.state == "blocked"
    assert _FIRST["summary"] not in (tmp_path / "llm.jsonl").read_text("utf-8")
    assert "assert accept(9)" not in str(material)
    (original,) = entry.find_pilot_repair_history(task_id=_TASK)
    assert original.mixed and len(set(original.mixed.verification.pins)) == 2
    assert "assert accept(9)" not in original.model_dump_json()


_PILOT = entry._invoke_pilot


def test_t1_no_implicit_recovery(
    ready: PilotDeveloperRun,
    roles: tuple[Mock, Mock, Mock],
    pilot: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _blocked(ready, roles[2])
    assert state.test and state.review and _verify(ready, True, _CHECKS) == state
    with pytest.raises(TaskConflictError):
        entry.review_pilot_audit_defect(
            test_run=state.test.run,
            review_run=state.review.run,
            authorized=True,
            execution_stopped=True,
        )
    with pytest.raises(TaskConflictError):
        record_review_note(state.review.run, _NOTE, authorized=True)
    with pytest.raises(TaskConflictError):
        claim_coverage_revision(
            state.review.run,
            _NOTE.reference,
            authorized=True,
            execution_stopped=True,
            role_available=True,
        )
    with monkeypatch.context() as foreign, pytest.raises(PermissionError):
        foreign.setenv("CODEX_THREAD_ID", dev._TASK_ID)
        _ask(state)
    for flag in ("verified", "authorized", "stopped"):
        with pytest.raises(PermissionError):
            _ask(
                state,
                verified=flag != "verified",
                authorized=flag != "authorized",
                stopped=flag != "stopped",
            )
    pilot.assert_not_called()
    assert not entry.find_pilot_repair_history(task_id=_TASK)
    assert _ask(state) == _APPROVE
    assert _verify(ready, True, _CHECKS).review == state.review
    pilot.assert_called_once()
    roles[1].assert_called_once()
    roles[2].assert_called_once()


def test_t1_direct_cannot_claim(
    developer_project: Path, fixed_tests: Mock, roles: tuple[Mock, Mock, Mock], pilot: Mock
) -> None:
    state = _blocked(_prepare(developer_project, native=False), roles[2], native=False)
    with pytest.raises(TaskConflictError):
        _ask(state)
    pilot.assert_not_called()
    assert not entry.find_pilot_repair_history(task_id=_TASK)


@pytest.mark.parametrize(
    "case",
    [
        "wrong_id",
        "wrong_task",
        "expired",
        "resolved",
        "unlocated",
        *_EXTRA_TESTS,
        "scenario",
        "permission",
        "other_block",
        "duplicate",
        "plan",
    ],
)
def test_t2_reject_each_invalid_basis(
    developer_project: Path,
    fixed_tests: Mock,
    roles: tuple[Mock, Mock, Mock],
    pilot: Mock,
    case: str,
) -> None:
    run = _prepare(
        developer_project, allow_last=case != "permission", extra_test=_EXTRA_TESTS.get(case)
    )
    summary = _STANDARD
    if case == "other_block":
        summary = _mixed(_FIRST | {"reason": "tool_unavailable"}, _GAP)
    elif case in _EXTRA_TESTS:
        summary = _mixed(_FIRST | {"path": _EXTRA_TESTS[case]}, _GAP)
    state = _blocked(run, roles[2], summary)
    review, note = state.review, _NOTE
    assert review and review.block_detail
    if case in ("wrong_id", "wrong_task"):
        key = "task_id" if case == "wrong_task" else "call_id"
        review = review.model_copy(update={"run": review.run.model_copy(update={key: "f" * 32})})
    elif case == "scenario":
        note = _coverage(("A2", "T1"))
    elif case == "duplicate":
        note = _coverage(("A2", "T2"), ("A2", "T2"))
    elif case == "plan":
        note = note.model_copy(
            update={"gaps": (note.gaps[0].model_copy(update={"action": "change_plan"}),)}
        )
    elif case in ("expired", "resolved", "unlocated"):
        with lock_task_store() as db, db:
            if case == "expired":
                db.execute(
                    "INSERT INTO pilot_audit_history "
                    "(task_id,developer_call_id,test_call_id,call_id,candidate_tree,"
                    "state,retry_of) SELECT task_id,developer_call_id,test_call_id,?,"
                    "candidate_tree,'started',call_id FROM pilot_audit_history",
                    ("e" * 32,),
                )
            elif case == "resolved":
                db.execute("UPDATE pilot_audit_history SET state='passed',block_detail=NULL")
            else:
                assert review.block_detail
                detail = review.block_detail.model_dump_json().replace(_CODE[0], dev._PATH)
                db.execute("UPDATE pilot_audit_history SET block_detail=?", (detail,))
        if case == "unlocated":
            review = find_pilot_review(_TASK)
            assert review and review.block_detail
    with pytest.raises(_REJECT):
        _ask(state, note, review=review)
    pilot.assert_not_called()
    assert not entry.find_pilot_repair_history(task_id=_TASK)
    assert entry.find_pilot_developer_run(task_id=_TASK) == run


def _expected(coverage: CoverageReview) -> dict[tuple[str, str], str]:
    expressions = {
        ("A1", "T1"): "assert not accept(0)",
        ("A2", "T2"): "assert not accept(10)",
        ("A2", "H4"): "assert accept(9)",
    }
    return {
        (g.criterion, g.scenario): expressions.get((g.criterion, g.scenario), "assert accept(3)")
        for g in coverage.gaps
    }


def test_reject_unusable_pins_before_reserving(
    ready: PilotDeveloperRun, roles: tuple[Mock, Mock, Mock], pilot: Mock
) -> None:
    state = _blocked(ready, roles[2])
    assert state.review and state.test
    approved = _expected(_NOTE)
    for invalid in (
        {("A2", "T2"): "assert not accept(10)"},
        approved | {("A2", "H3"): "assert accept(7)"},
        approved | {("A2", "H4"): "assert (not accept(10)), 'same'"},
        approved | {("A2", "H4"): "assert accept(5)"},
        approved | {("A2", "H4"): "assert True"},
        approved | {("A2", "H4"): "assert accept(9); assert accept(8)"},
    ):
        with pytest.raises(TaskConflictError, match="场景断言"):
            entry.review_pilot_mixed_repair(
                test_run=state.test.run,
                review=state.review,
                coverage=_NOTE,
                expected_assertions=invalid,
                originals_verified=True,
                authorized=True,
                execution_stopped=True,
            )
        pilot.assert_not_called()
        assert not entry.find_pilot_repair_history(task_id=_TASK)
    assert _ask(state) == _APPROVE
    pilot.assert_called_once()


def test_only_selected_pytest_nodes_supply_assertions() -> None:
    from workbench.workflow.pilot_mixed_repair import _assertion_hashes

    source = """
def test_other(): assert accept(9)
def helper(): assert accept(0)
class TestRange:
    def test_limit(self):
        assert not accept(10)
        return
        assert accept(9)
    @pytest.mark.skip
    def test_skip(self):
        assert accept(9)
"""
    target = "tests/test_range.py::TestRange::test_limit"
    outside = _assertion_hashes("def test_x(): assert (not accept(10)), 'msg'", _OTHER)
    assert len(outside) == 1
    assert _assertion_hashes(source, target) == outside
    assert _assertion_hashes(source, target.rsplit("::", 1)[0]) == outside
    assert _assertion_hashes(source, "tests/test_range.py::test_other").isdisjoint(outside)
    assert not _assertion_hashes(source, "tests/test_range.py::helper")
    with pytest.raises(TaskConflictError, match="同名测试"):
        _assertion_hashes(source + "def test_other(): pass", _OTHER)


def test_explicit_collection_overrides_cannot_supply_missing_assertions() -> None:
    from workbench.workflow.pilot_mixed_repair import _assertion_hashes

    plain = "class TestRange:\n    def test_limit(self): assert not accept(10)\n"
    assert len(_assertion_hashes(plain, _OTHER)) == 1
    for body in (
        "__test__ = False",
        "__test__: bool = False",
        "__test__, marker = False, 1",
        "marker, [__test__] = 1, [False]",
        "flag = __test__ = False",
        "def __init__(self): pass",
        "def __new__(cls): pass",
        "pytestmark = pytest.mark.skip",
        "test_limit.__test__ = False",
    ):
        assert not _assertion_hashes(plain + "    " + body + "\n", _OTHER)
    for override in ("__test__", "TestRange.__test__", "TestRange.test_limit.__test__"):
        assert not _assertion_hashes(plain + override + " = False\n", _OTHER)
    hidden = "def test_limit(): assert not accept(10)\ntest_limit.__test__ = False\n"
    assert not _assertion_hashes(hidden, _OTHER)
    assert not _assertion_hashes(plain + "marker, TestRange.__test__ = 1, False\n", _OTHER)
    assert _assertion_hashes(plain + "reference = TestRange\n", _OTHER)
    assert not _assertion_hashes(plain.replace("TestRange:", "TestRange(Base):"), _OTHER)


def test_node_pins_parse_without_running_the_candidate() -> None:
    from workbench.workflow.pilot_mixed_repair import _assertion_hashes

    path = _EXTRA_TESTS["frontend_test_as_defect"]
    source = """
throw new Error('candidate must not execute')
test('range', () => {
  assert.ok(accept(9))
  assert.ok((accept(9)), 'another message')
  // assert.equal(accept(10), false)
})
test.skip('skip', () => { assert.equal(accept(10), false) })
"""
    one = _assertion_hashes(source, path)
    both = _assertion_hashes(source.replace("// assert", "assert"), path)
    assert len(one) == 1 and len(both) == 2 and one < both
    with pytest.raises(TaskConflictError, match="场景断言"):
        _assertion_hashes("test('broken', () => {", path)
