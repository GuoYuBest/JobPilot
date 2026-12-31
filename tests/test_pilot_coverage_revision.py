"""在原生与直连入口核对同号补测的写入范围、完整复验和交付。"""

from collections.abc import Callable
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path
from unittest.mock import Mock

import pytest
import test_pilot_developer as dev
import test_pilot_lifecycle as flow
from test_pilot_lifecycle import approved as approved
from test_pilot_lifecycle import developer_project as developer_project
from test_pilot_lifecycle import pilot as pilot
from test_pilot_lifecycle import roles as roles
from test_pilot_repair import _ready_repair
from test_pilot_review_detail import _reply
from test_pilot_supplement import _blocked, _supplement
from test_pilot_workflow import _SCOPE, _TARGET

from workbench.agents.pilot_developer import PilotDeveloperReport
from workbench.workflow import entry, pilot_test_checks
from workbench.workflow.pilot_coverage import claim_coverage_revision, find_coverage_test
from workbench.workflow.pilot_developer import PilotDeveloperRun
from workbench.workflow.pilot_lifecycle import Deliver, Development, ReviseTests, Submit, Verify
from workbench.workflow.pilot_quality_bridge import _WorkflowStart, run_native_workflow
from workbench.workflow.pilot_review import (
    PilotReviewRun,
    claim_pilot_review,
    find_pilot_review,
    verify_review_before_delivery,
)
from workbench.workflow.pilot_state import PilotState, read_pilot_state
from workbench.workflow.pilot_supplement import (
    CoverageGap,
    CoverageReview,
    find_review_notes,
    record_review_note,
)
from workbench.workflow.pilot_test_checks import PilotApprovedCheck
from workbench.workflow.pilot_tester import PilotTesterRun
from workbench.workflow.task_store import TaskConflictError, lock_task_store

_OTHER = "tests/test_other.py"
_SERVICE = "backend/document.py"
_TEST = "def test_update(): assert open('README.md', encoding='utf-8').read().startswith('cand')"
_CHECKS = (
    replace(flow._behavior_check(_TARGET + "::test_update"), scenarios=flow._CASES[1:]),
    replace(flow._behavior_check(_OTHER, check_id="other"), scenarios=flow._CASES[:1]),
)
_NOTE = CoverageReview(
    reference="1" * 64,
    gaps=(CoverageGap(criterion="A1", scenario="T1", action="change_test"),),
)
_REJECTED = (TaskConflictError, PermissionError, ValueError)
pytestmark = pytest.mark.parametrize("approved", [_CHECKS], indirect=True)
_ROUTES = pytest.mark.parametrize("native", [False, True], ids=["direct", "native"])


@pytest.fixture(autouse=True)
def fixed_tests(
    developer_project: Path, roles: tuple[Mock, Mock, Mock], monkeypatch: pytest.MonkeyPatch
) -> Mock:
    """两条检查都属于 A1，只有 fixed 对应缺失场景 T1。"""
    (developer_project / "tests").mkdir()
    (developer_project / "backend").mkdir()
    (developer_project / _SERVICE).write_text("def title(): return 'before'\n", encoding="utf-8")
    (developer_project / _TARGET).write_text(_TEST, encoding="utf-8")
    (developer_project / _OTHER).write_text(
        "def test_title(): assert len('candidate') == 9\n", encoding="utf-8"
    )
    dev._git(developer_project, "add", "--", _TARGET, _OTHER, _SERVICE)
    dev._git(developer_project, "commit", "-m", "fixtures")

    def report(
        task_id: str, *, run: PilotTesterRun, on_started: Callable[[], None], **_: object
    ) -> str:
        assert task_id == flow._TASK and run.check_ids == ("fixed", "other")
        on_started()
        (box,) = (developer_project / "output/tests").glob("pilot-sandbox-*")
        results = []
        for key in run.check_ids:
            with redirect_stdout(StringIO()) as output:
                assert pilot_test_checks.main((box.name, key)) == 0
            results.append({"check_id": key, "outcome": output.getvalue().strip()})
        return dev._test_report(run, results=results)

    roles[1].side_effect = report
    check = Mock(side_effect=lambda root, targets: f"{targets[0]}: 1 passed")
    monkeypatch.setitem(pilot_test_checks._PYTHON, "pytest", check)
    return check


def _verify(
    run: PilotDeveloperRun, native: bool, checks: tuple[PilotApprovedCheck, ...] = _CHECKS
) -> PilotState:
    if native:
        request = _WorkflowStart(
            developer_run=run,
            checks=checks,
            authorized=True,
            tester_available=True,
            developer_available=True,
            review_scope=_SCOPE,
        )
        result = run_native_workflow(request, lambda _: None)
        state = read_pilot_state(run)
        assert result.review == state.review
        return state
    outcome = flow._advance(event=Verify(run, checks, _SCOPE))
    assert outcome.state and outcome.phase == outcome.state.phase
    return outcome.state


def _start(
    approved: Development,
    root: Path,
    reviewer: Mock,
    native: bool,
    *,
    allow_target: bool = True,
    category: str = "missing_test",
) -> tuple[Development, PilotState]:
    matrix = approved.handoff.matrix
    assert matrix
    paths = (dev._PATH, _OTHER, _SERVICE) + ((_TARGET,) if allow_target else ())
    matrix = matrix.model_copy(update={"check_ids": ("other", "fixed", "fixed")})
    handoff = approved.handoff.model_copy(update={"allowed_paths": paths, "matrix": matrix})
    development = replace(approved, handoff=handoff)
    if native:
        run = entry.claim_pilot_developer(
            decision=approved.decision,
            manager_report=approved.manager_report,
            handoff=handoff,
            allowed_paths=paths,
            authorized=True,
            role_available=True,
        )
        entry.record_pilot_developer_stage(run=run, status="started")
        (root / dev._PATH).write_text("candidate", encoding="utf-8")
        dev._status(run, "ready")
    else:
        assert flow._advance(event=development).phase == "developing"
        (root / dev._PATH).write_text("candidate", encoding="utf-8")
        run = flow._submit(development)
    reviewer.side_effect = _reply(f"{category} | A1")
    state = _verify(run, native)
    assert state.phase == "review" and state.review and state.review.state == "blocked"
    assert state.review.block_detail and state.review.block_detail.category == category
    assert state.test and state.test.state == "passed"
    return development, state


def _claim(
    state: PilotState,
    audit: PilotReviewRun,
    reference: str = _NOTE.reference,
    *,
    authorized: bool = True,
    stopped: bool = True,
) -> PilotDeveloperRun:
    if state.is_direct:
        event = ReviseTests(state.developer_run, audit, reference, stopped)
        result = flow._query(event=event, authorized=authorized)
        assert result.phase == flow._query().phase == "revising"
        assert result.run == state.developer_run
        return state.developer_run
    return claim_coverage_revision(
        audit, reference, authorized=authorized, execution_stopped=stopped, role_available=True
    )


@_ROUTES
def test_coverage_cannot_expand_original_permission(
    approved: Development, developer_project: Path, roles: tuple[Mock, Mock, Mock], native: bool
) -> None:
    _, state = _start(approved, developer_project, roles[2], native, allow_target=False)
    assert state.review
    audit = state.review.run
    record_review_note(audit, _NOTE, authorized=True)
    with pytest.raises(TaskConflictError):
        _claim(state, audit)
    assert read_pilot_state(state.developer_run) == state
    assert find_coverage_test(audit) is None
    roles[1].assert_called_once()
    roles[2].assert_called_once()


@_ROUTES
def test_coverage_requires_new_test_only_candidate_and_full_review(
    approved: Development,
    developer_project: Path,
    roles: tuple[Mock, Mock, Mock],
    fixed_tests: Mock,
    native: bool,
) -> None:
    _, tester, reviewer = roles
    passed_review = reviewer.side_effect
    development, state = _start(approved, developer_project, reviewer, native)
    assert state.test and state.review and state.candidate_tree
    audit, previous = state.review.run, state.developer_run
    with pytest.raises(TaskConflictError):
        _claim(state, audit)
    for index, action in enumerate(("change_plan", "change_both", "manual_check"), 2):
        gap = _NOTE.gaps[0].model_copy(update={"action": action})
        note = CoverageReview(reference=str(index) * 64, gaps=(gap,))
        record_review_note(audit, note, authorized=True)
        with pytest.raises(TaskConflictError):
            _claim(state, audit, note.reference)
    record_review_note(audit, _NOTE, authorized=True)
    with pytest.raises(PermissionError):
        _claim(state, audit, authorized=False)
    with pytest.raises(PermissionError):
        _claim(state, audit, stopped=False)
    with pytest.raises(TaskConflictError):
        _claim(state, audit, "f" * 64)
    with pytest.raises(TaskConflictError):
        _claim(state, audit.model_copy(update={"call_id": "f" * 32}))
    with pytest.raises(_REJECTED):
        claim_coverage_revision(
            audit, _NOTE.reference, authorized=True, execution_stopped=True, role_available=False
        )
    original = developer_project / dev._PATH
    original.write_text("drift", encoding="utf-8")
    with pytest.raises(_REJECTED):
        _claim(state, audit)
    original.write_text("candidate", encoding="utf-8")
    assert read_pilot_state(previous) == state
    run = _claim(state, audit)
    with pytest.raises(_REJECTED):
        _claim(state, audit)
    if native:
        assert entry.verify_pilot_developer_launch(run=run, authorized=True) == (_TARGET,)
        entry.record_pilot_developer_stage(run=run, status="started")
        for status in ("blocked", "failed"):
            report = dev._receipt(run, status=status, changed_paths=[_SERVICE])
            assert PilotDeveloperReport.model_validate_json(report).changed_paths == (_SERVICE,)
            with pytest.raises((ValueError, TaskConflictError)):
                entry.record_pilot_developer_stage(
                    run=run, status=status, execution_stopped=True, report=report
                )
            assert read_pilot_state(run).developer_status == "started"

    def submit() -> PilotDeveloperRun:
        if native:
            _ready_repair(run, (_TARGET,))
            return run
        updated = flow._advance(event=Submit(development, True, previous))
        assert updated.phase == "preflight" and updated.run
        return updated.run

    with pytest.raises(_REJECTED):
        submit()
    target = developer_project / _TARGET
    target.write_text(_TEST.replace(".startswith('cand')", " == 'candidate'"), encoding="utf-8")
    for path in (original, developer_project / _SERVICE, developer_project / _OTHER):
        saved = path.read_bytes()
        path.write_text("outside", encoding="utf-8")
        with pytest.raises(_REJECTED):
            submit()
        path.write_bytes(saved)
    if native:
        with pytest.raises(_REJECTED):
            _ready_repair(run, (dev._PATH, _TARGET))
    candidate = submit()
    assert candidate.task_id == previous.task_id and candidate.call_id != previous.call_id
    assert entry.find_pilot_tester_run(task_id=flow._TASK) is None
    with lock_task_store() as db, pytest.raises(TaskConflictError):
        verify_review_before_delivery(db, candidate)
    for changed in (
        replace(_CHECKS[1], timeout_seconds=111),
        replace(_CHECKS[1], targets=(_OTHER, _TARGET)),
    ):
        with pytest.raises(TaskConflictError):
            _verify(candidate, native, (_CHECKS[0], changed))
    signed = target.read_bytes()
    target.write_text("drift", encoding="utf-8")
    with pytest.raises(_REJECTED):
        _verify(candidate, native)
    target.write_bytes(signed)
    tester.assert_called_once()
    reviewer.assert_called_once()

    def check_pending_review(*args: object, **kwargs: object) -> str:
        current = entry.find_pilot_tester_run(task_id=flow._TASK)
        assert (
            current
            and current.state == "passed"
            and current.run.developer_call_id == candidate.call_id
        )
        with lock_task_store() as db, pytest.raises(TaskConflictError):
            verify_review_before_delivery(db, candidate)
        return str(passed_review(*args, **kwargs))

    reviewer.side_effect = check_pending_review
    final = _verify(candidate, native)
    assert final.phase == "delivery" and final.test and final.review
    assert final.test.state == final.review.state == "passed"
    assert state.repair_round == final.repair_round == 0
    assert final.candidate_tree == final.review.run.candidate_tree != state.candidate_tree
    assert final.test.run.call_id == final.review.run.test_call_id != state.test.run.call_id
    assert final.review.run.call_id != audit.call_id and final.review.retry_of is None
    assert final.budget_digest == state.budget_digest and state.budget_digest
    assert final.check_manifest == state.check_manifest and state.check_manifest
    assert tester.call_count == reviewer.call_count == 2
    assert [c.args[1] for c in fixed_tests.call_args_list] == [list(c.targets) for c in _CHECKS] * 2
    paths = dev._git(
        developer_project, "diff", "--name-only", state.candidate_tree, final.candidate_tree
    )
    assert paths == _TARGET
    dev._git(developer_project, "add", "--", _TARGET)
    commit = dev._commit_file(developer_project, dev._PATH, "candidate")
    if native:
        dev._complete(candidate, commit)
    else:
        assert flow._advance(event=Deliver(candidate, commit, True)).phase == "completed"
    assert find_pilot_review(flow._TASK, call_id=audit.call_id) == state.review
    assert find_coverage_test(audit) == state.test and _NOTE in find_review_notes(audit)


def test_direct_revision_cannot_reuse_prior_supplement_reference(
    approved: Development, developer_project: Path, roles: tuple[Mock, Mock, Mock]
) -> None:
    _, tester, reviewer = roles
    development, first = _start(
        approved, developer_project, reviewer, native=False, category="missing_evidence"
    )
    original = _supplement(first)
    retry = Verify(first.developer_run, _CHECKS, _SCOPE, review_retry=original)
    gap = _blocked(retry, reviewer, "missing_test | A1")
    assert gap.review and gap.review.retry_of == original.blocked_call_id
    assert gap.review.block_detail and gap.review.block_detail.category == "missing_test"
    record_review_note(gap.review.run, _NOTE, authorized=True)
    previous = _claim(gap, gap.review.run)
    (developer_project / _TARGET).write_text(
        _TEST.replace(".startswith('cand')", " == 'candidate'"), encoding="utf-8"
    )
    updated = flow._advance(event=Submit(development, True, previous))
    assert updated.run and updated.run.task_id == first.developer_run.task_id
    current = _blocked(Verify(updated.run, _CHECKS, _SCOPE), reviewer, "missing_evidence | A1")
    assert current.test and current.test.state == "passed" and current.review
    request = _supplement(current)
    assert request.candidate_tree != original.candidate_tree
    assert request.test_call_id != original.test_call_id and request.items == original.items
    with pytest.raises(TaskConflictError):
        claim_pilot_review(current.test.run, retry=request)
    assert flow._query().state == current
    assert find_pilot_review(flow._TASK, call_id=gap.review.run.call_id) == gap.review
    # 只换原件引用即可认领，拒绝旧引用不能消耗新候选的续审机会。
    item = request.items[0].model_copy(update={"reference": "9" * 64})
    fresh = request.model_copy(update={"items": (item,)})
    claimed, created = claim_pilot_review(current.test.run, retry=fresh)
    assert created and claimed.state == "claimed" and claimed.retry_of == current.review.run.call_id
    assert claim_pilot_review(current.test.run, retry=fresh) == (claimed, False)
    assert tester.call_count == 2 and reviewer.call_count == 3
