"""在隔离 Git 和任务库中，从首次规划验证同号直连开发、验收与交付。"""

import json
from collections.abc import Callable
from contextlib import redirect_stdout
from dataclasses import replace
from functools import partial
from io import StringIO
from pathlib import Path
from typing import cast
from unittest.mock import Mock

import pytest
import test_pilot_developer as dev
from test_pilot_developer import developer_project as developer_project
from test_pilot_graph import roles as roles
from test_pilot_workflow import _SCOPE, _TARGET, _fake_tester

from workbench.tools.tool_scope import ToolError
from workbench.workflow import entry, pilot_test_checks
from workbench.workflow.pilot_codex import (
    ManualRepairApproval,
    find_manual_repair,
    submit_codex_candidate,
)
from workbench.workflow.pilot_developer import PilotDeveloperRun
from workbench.workflow.pilot_lifecycle import (
    Deliver,
    Development,
    ManagerReturn,
    PlanRequest,
    Repair,
    Submit,
    Verify,
    run_pilot_lifecycle,
)
from workbench.workflow.pilot_native_run import PilotNativeRunError
from workbench.workflow.pilot_test_checks import PilotApprovedCheck
from workbench.workflow.pilot_tester import PilotTesterRun, PilotTestRetry, read_pilot_test_retry
from workbench.workflow.task_store import TaskConflictError

# developer_project 已有另一条规划记录，保留它以检验串号保护。
_TASK = dev._OTHER
_SUBMISSION = "e" * 32
_PLAN = PlanRequest("更新项目说明")
_DISPATCH = dev._DISPATCH.model_copy(update={"task_id": _TASK})
_APPROVAL = dev._FINISH.model_copy(update={"task_id": _TASK})
_REPORT = json.dumps(json.loads(dev._MANAGER) | {"task_id": _TASK})
_CHECKS = (PilotApprovedCheck("fixed", "pytest", (_TARGET,)),)
_query = partial(run_pilot_lifecycle, task_id=_TASK, submission_id=_SUBMISSION)
_advance = partial(_query, authorized=True, tester_available=True)


@pytest.fixture
def pilot(
    developer_project: Path, roles: tuple[Mock, Mock, Mock], monkeypatch: pytest.MonkeyPatch
) -> Mock:
    (developer_project / ".git/info/exclude").write_text("/output/tests/*\n", encoding="utf-8")
    invoke = Mock(side_effect=(_DISPATCH, _APPROVAL))
    monkeypatch.setattr(entry, "_invoke_pilot", invoke)
    return invoke


@pytest.fixture
def approved(pilot: Mock) -> Development:
    first = _advance(event=_PLAN)
    assert first.phase == "manager" and first.decision == _DISPATCH
    repeated = _advance(event=_PLAN)
    assert repeated.phase == _query().phase == "manager" and repeated.decision is None
    pilot.assert_called_once()
    result = _advance(event=ManagerReturn(_PLAN.text, first.decision, _REPORT))
    assert result.phase == "approved" and result.decision == _APPROVAL
    assert _query().decision is None and pilot.call_count == 2
    handoff = dev._handoff().model_copy(update={"task_id": _TASK})
    return Development(result.decision, _REPORT, handoff)


@pytest.fixture
def developing(approved: Development, developer_project: Path) -> Development:
    assert _advance(event=approved).phase == _query().phase == "developing"
    (developer_project / dev._PATH).write_text("candidate", encoding="utf-8")
    return approved


def _submit(development: Development) -> PilotDeveloperRun:
    result = _query(event=Submit(development, True), authorized=True)
    assert result.phase == "preflight" and result.run is not None
    assert result.run.task_id == _TASK and _query().run == result.run
    return result.run


def test_lifecycle_repeated_plan_returns_original_task(pilot: Mock) -> None:
    first = _advance(event=_PLAN)
    repeated = _advance(task_id="f" * 32, event=_PLAN)
    assert first.task_id == repeated.task_id == _TASK
    assert first.decision == _DISPATCH and repeated.decision is None
    assert repeated == _query() and repeated.phase == "manager"
    pilot.assert_called_once()


def test_lifecycle_query_reads_saved_candidate_after_drift(
    developer_project: Path, developing: Development, roles: tuple[Mock, Mock, Mock]
) -> None:
    _submit(developing)
    original = _query()
    assert original.state and original.state.candidate_tree
    (developer_project / dev._PATH).write_text("drift after submission", encoding="utf-8")
    objects = developer_project / ".git/objects"
    before = set(objects.rglob("*"))
    assert _query() == original
    assert set(objects.rglob("*")) == before
    for role in roles:
        role.assert_not_called()


@pytest.mark.parametrize("combined", [True, False])
def test_lifecycle_requires_explicit_tester_availability(
    developing: Development, roles: tuple[Mock, Mock, Mock], combined: bool
) -> None:
    event = (
        Submit(developing, True, checks=_CHECKS, review_scope=_SCOPE)
        if combined
        else Verify(_submit(developing), _CHECKS, _SCOPE)
    )
    original = _query()
    with pytest.raises(PermissionError):
        _query(event=event, authorized=True)
    for available in (False, cast(bool, 1)):
        with pytest.raises(PermissionError):
            _query(event=event, authorized=True, tester_available=available)
    assert _query() == original
    assert entry.find_pilot_tester_run(task_id=_TASK) is None
    for role in roles:
        role.assert_not_called()


def test_combined_submit_without_coverage_keeps_preflight_snapshot(
    developing: Development, roles: tuple[Mock, Mock, Mock]
) -> None:
    invalid = replace(_CHECKS[0], acceptance=("unapproved",))
    result = _advance(event=Submit(developing, True, checks=(invalid,), review_scope=_SCOPE))
    assert result.phase == "preflight" and result.run and result.state == _query().state
    assert result.verification and result.verification.status == "preflight_blocked"
    for role in roles:
        role.assert_not_called()
    assert _advance(event=Verify(result.run, _CHECKS, _SCOPE)).phase == "delivery"


@pytest.mark.parametrize("combined", [True, False])
def test_lifecycle_delivers_accepted_tree(
    developer_project: Path,
    developing: Development,
    roles: tuple[Mock, Mock, Mock],
    pilot: Mock,
    combined: bool,
) -> None:
    if combined:
        result = _advance(event=Submit(developing, True, checks=_CHECKS, review_scope=_SCOPE))
    else:
        result = _advance(event=Verify(_submit(developing), _CHECKS, _SCOPE))
    candidate = result.run
    assert candidate and candidate.task_id == _TASK
    verify = Verify(candidate, _CHECKS, _SCOPE)
    assert result.phase == "delivery" and result.commit_id is None
    state = result.state
    assert state and state.test and state.review and state.is_direct
    assert state.test.state == state.review.state == "passed"
    assert state.test.run.candidate_tree == state.review.run.candidate_tree == state.candidate_tree
    assert _advance(event=verify).state == _query().state == state

    wrong = dev._commit_file(developer_project, dev._PATH, "different content")
    with pytest.raises(ValueError, match="候选树"):
        _advance(event=Deliver(candidate, wrong, True))
    assert _query().phase == "delivery" and _query().commit_id is None
    commit = dev._commit_file(developer_project, dev._PATH, "candidate")
    assert dev._git(developer_project, "rev-parse", "HEAD^{tree}") == state.candidate_tree
    with pytest.raises(ValueError, match="已结束"):
        _advance(event=Deliver(candidate, commit, False))
    completed = _advance(event=Deliver(candidate, commit, True))
    assert completed.phase == _query().phase == "completed"
    assert completed.commit_id == _query().commit_id == commit
    assert pilot.call_count == 2
    for role in roles:
        role.assert_called_once()


def test_lifecycle_rejects_invalid_transitions(
    pilot: Mock, roles: tuple[Mock, Mock, Mock], monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(PermissionError):
        _query(event=_PLAN)
    assert entry.find_pilot_submission(submission_id=_SUBMISSION) is None
    pilot.assert_not_called()
    _advance(event=_PLAN)
    with pytest.raises(TaskConflictError):
        _query(submission_id=dev._SUBMISSION)
    with pytest.raises(TaskConflictError):
        _advance(event=ManagerReturn(_PLAN.text, dev._DISPATCH, dev._MANAGER))
    handoff = dev._handoff().model_copy(update={"task_id": _TASK})
    development = Development(_APPROVAL, _REPORT, handoff)
    with pytest.raises(TaskConflictError):
        _advance(event=development)
    pilot.assert_called_once()
    _advance(event=ManagerReturn(_PLAN.text, _DISPATCH, _REPORT))
    with pytest.raises(PermissionError):
        _query(event=development)
    with monkeypatch.context() as foreign:
        foreign.setenv("CODEX_THREAD_ID", dev._TASK_ID)
        with pytest.raises((TaskConflictError, PermissionError)):
            _advance(event=development)
    forged = _APPROVAL.model_copy(update={"reason": "未核实的决定"})
    with pytest.raises(TaskConflictError):
        _advance(event=Development(forged, _REPORT, handoff))
    with pytest.raises(TaskConflictError):
        _advance(event=Submit(development, True))
    assert _query().phase == "approved"
    _advance(event=development)
    with pytest.raises(PermissionError):
        _advance(event=Submit(development, False))
    for checks, scope in [(_CHECKS * 33, _SCOPE), (_CHECKS, " "), ((), _SCOPE)]:
        with pytest.raises(ValueError):
            _query(
                event=Submit(development, True, checks=checks, review_scope=scope), authorized=True
            )
    assert _query().phase == "developing" and _query().run is None
    assert pilot.call_count == 2
    for role in roles:
        role.assert_not_called()


@pytest.mark.parametrize("test_failed", [True, False])
def test_lifecycle_repairs_verified_failures(
    developer_project: Path,
    developing: Development,
    roles: tuple[Mock, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    test_failed: bool,
) -> None:
    candidate = _submit(developing)
    probe, tester, reviewer = roles
    passed_review = reviewer.side_effect
    defects = [
        {"path": dev._PATH, "summary": "第一段遗漏参数说明"},
        {"path": dev._PATH, "summary": "第二段遗漏错误说明"},
    ]

    def report_defects(*args: object, **kwargs: object) -> str:
        report = json.loads(passed_review(*args, **kwargs))
        return json.dumps(report | {"status": "defects", "summary": json.dumps(defects)})

    if test_failed:
        tester = _fake_tester(monkeypatch, developer_project, fails=True)
    else:
        reviewer.side_effect = report_defects
    verify = Verify(candidate, _CHECKS, _SCOPE)
    failure = _advance(event=verify)
    assert failure.phase == "repair" and failure.state and failure.state.test
    assert failure.failed_checks == (("fixed",) if test_failed else ())
    assert [item.model_dump() for item in failure.defects] == ([] if test_failed else defects)
    assert _query().failed_checks == failure.failed_checks and _query().defects == failure.defects
    assert reviewer.call_count == int(not test_failed)
    with pytest.raises(TaskConflictError):
        _advance(event=Deliver(candidate, "0" * 40, True))
    with pytest.raises(PermissionError):
        _advance(event=Repair(candidate, False))
    assert _advance(event=Repair(candidate, True)).phase == _query().phase == "revising"
    with pytest.raises(TaskConflictError):
        _advance(event=Repair(candidate, True))
    with pytest.raises(TaskConflictError):
        _advance(event=verify)
    revision = Submit(developing, True, candidate)
    with pytest.raises(TaskConflictError):
        _advance(event=revision)
    (developer_project / dev._PATH).write_text("revised", encoding="utf-8")
    with pytest.raises(TaskConflictError):
        _advance(event=Submit(developing, True))
    stale = candidate.model_copy(update={"call_id": dev._TASK_ID})
    with pytest.raises(TaskConflictError):
        _advance(event=replace(revision, previous=stale))
    updated = _advance(event=revision)
    assert updated.phase == "preflight" and updated.run and updated.run != candidate
    assert updated.run.task_id == _TASK and _query().run == updated.run
    with pytest.raises(TaskConflictError):
        _advance(event=revision)
    with pytest.raises(TaskConflictError):
        _advance(event=verify)
    assert _query().run == updated.run and reviewer.call_count == int(not test_failed)
    tester.assert_called_once()
    probe.assert_called_once()

    previous = failure.state.review
    retest = _fake_tester(
        monkeypatch, developer_project, prior_review=previous.run if previous else None
    )
    reviewer.side_effect = passed_review
    passed = _advance(event=Verify(updated.run, _CHECKS, _SCOPE))
    assert passed.phase == "delivery" and not passed.failed_checks and not passed.defects
    assert passed.state and passed.state.repair_round == 1
    assert passed.state.candidate_tree != failure.state.candidate_tree
    assert passed.state.test and passed.state.test.run != failure.state.test.run
    assert passed.state.review and passed.state.review.state == "passed"
    assert reviewer.call_count == 1 + int(not test_failed)
    retest.assert_called_once()


def _waiting_ids(project: Path, phase: str) -> list[str]:
    from langgraph.checkpoint.sqlite import SqliteSaver

    path = project.parent / "tasks.graph.sqlite3"
    with SqliteSaver.from_conn_string(str(path)) as saver:
        return [
            point.checkpoint["id"]
            for point in saver.list(None)
            if point.checkpoint["channel_values"].get("phase") == phase
            and any(name == "__interrupt__" for _, name, _ in point.pending_writes or ())
            and not any(name == "__resume__" for _, name, _ in point.pending_writes or ())
        ]


def test_lifecycle_repair_limit(
    developer_project: Path,
    developing: Development,
    roles: tuple[Mock, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe, _, reviewer = roles
    passed_review = reviewer.side_effect

    def review(*args: object, **kwargs: object) -> str:
        report = json.loads(passed_review(*args, **kwargs))
        pending = _query()
        assert pending.run and pending.phase == "review" and not pending.defects
        with pytest.raises(TaskConflictError):
            _advance(event=Deliver(pending.run, "0" * 40, True))
        if reviewer.call_count <= 2:
            report.update(status="defects", summary=f"{dev._PATH} | 第二段遗漏错误说明")
        return json.dumps(report)

    reviewer.side_effect = review
    run = _submit(developing)
    prior_review = None
    prior_approval = None
    trees: set[str] = set()
    # 首版及三轮返修交替出现独测失败、审查缺陷。额外批准一次后仍失败。
    for number, failed in enumerate((True, False, True, False, True)):
        tester = _fake_tester(
            monkeypatch, developer_project, fails=failed, prior_review=prior_review
        )
        result = _advance(event=Verify(run, _CHECKS, _SCOPE))
        tester.assert_called_once()
        state = result.state
        assert result.phase == "repair" and state and state.test and state.repair_round == number
        assert state.test.run.developer_call_id == run.call_id and run.task_id == _TASK
        assert state.candidate_tree == state.test.run.candidate_tree
        assert state.candidate_tree not in trees
        trees.add(state.candidate_tree)
        if failed:
            assert result.failed_checks == ("fixed",) and state.review is None
        else:
            assert result.defects and state.review and state.review.state == "defects"
            assert state.review.run.test_call_id == state.test.run.call_id
            prior_review = state.review.run

        manual = None
        if number < 3:
            assert state.recovery == "verify_defect"
        else:
            assert state.recovery == "manual_approval"
            original = _waiting_ids(developer_project, "manual_approval")
            assert len(original) == 1
            with pytest.raises(TaskConflictError, match="上限"):
                _advance(event=Repair(run, True))
            manual = ManualRepairApproval(
                approval_id=str(number) * 32,
                confirmed=True,
                test=state.test.run,
                review_call_id=state.review.run.call_id if state.review else None,
            )
            with pytest.raises(PermissionError):
                _advance(event=Repair(run, False, manual))
            with pytest.raises(PermissionError):
                _advance(event=Repair(run, True, manual.model_copy(update={"confirmed": False})))
            if prior_approval:
                with pytest.raises(TaskConflictError):
                    _advance(event=Repair(run, True, prior_approval))
                reused = manual.model_copy(update={"approval_id": prior_approval.approval_id})
                with pytest.raises(TaskConflictError, match="已使用"):
                    _advance(event=Repair(run, True, reused))
            else:
                with pytest.raises(TaskConflictError):
                    _advance(
                        event=Repair(run, True, manual.model_copy(update={"review_call_id": None}))
                    )
            assert _query().state == state and find_manual_repair(run) is None
            assert _waiting_ids(developer_project, "manual_approval") == original
            prior_approval = manual

        repair = Repair(run, True, manual)
        returned = _advance(event=repair)
        assert returned.phase == "revising" and find_manual_repair(run) == manual
        assert not _waiting_ids(developer_project, "manual_approval")
        with pytest.raises(TaskConflictError):
            _advance(event=repair)
        (developer_project / dev._PATH).write_text(f"revision {number + 1}", encoding="utf-8")
        submitted = _advance(event=Submit(developing, True, run))
        assert submitted.phase == "preflight" and submitted.run and submitted.run != run
        run = submitted.run

    final_tester = _fake_tester(monkeypatch, developer_project, prior_review=prior_review)
    final = _advance(event=Verify(run, _CHECKS, _SCOPE))
    final_tester.assert_called_once()
    assert final.phase == "delivery" and final.state and final.state.repair_round == 5
    assert final.state.test and final.state.review and final.state.review.state == "passed"
    assert final.state.review.run.test_call_id == final.state.test.run.call_id
    assert final.state.review.run.candidate_tree == final.state.test.run.candidate_tree
    assert final.state.candidate_tree not in trees and not final.failed_checks and not final.defects
    assert probe.call_count == 6 and reviewer.call_count == 3


@pytest.mark.parametrize("status", ["blocked", "failed"])
def test_mixed_receipt_lists_signed_failures_but_requires_manual_check(
    developer_project: Path,
    developing: Development,
    roles: tuple[Mock, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    status: str,
) -> None:
    from workbench.workflow.pilot_codex import return_codex_candidate

    run = _submit(developing)
    probe, tester, reviewer = roles
    slow = PilotApprovedCheck("slow", "pytest", (_TARGET + "::test_slow",), timeout_seconds=90)
    check = Mock(side_effect=[ToolError("check_failed", "1 failed", 1), ToolError("timeout")])
    monkeypatch.setitem(pilot_test_checks._PYTHON, "pytest", check)

    def mixed_report(
        task_id: str,
        *,
        run: PilotTesterRun,
        on_started: Callable[[], None],
        message: str,
        **_: object,
    ) -> str:
        (mailbox,) = (developer_project / "output/tests").glob("pilot-sandbox-*")
        assert task_id == _TASK and mailbox.name in message and run.check_ids == ("fixed", "slow")
        on_started()
        results = []
        for check_id in run.check_ids:
            with redirect_stdout(StringIO()) as output:
                assert pilot_test_checks.main((mailbox.name, check_id)) == 0
            results.append({"check_id": check_id, "outcome": output.getvalue().strip()})
        return dev._test_report(run, status=status, results=results)

    tester.side_effect = mixed_report
    verify = Verify(run, (*_CHECKS, slow), _SCOPE)
    blocked = _advance(event=verify)
    assert blocked.verification and blocked.verification.quality.status == "blocked"
    state = blocked.state
    assert state and state.test and state.test.state == "blocked" and state.test.results
    assert [(r.check_id, r.outcome, r.reason) for r in state.test.results] == [
        ("fixed", "failed", None),
        ("slow", "unverified", "timeout"),
    ]
    assert state.reason == "mixed.timeout" and state.recovery == "manual_check"
    saved = _query()
    assert saved.state == state and saved.phase == blocked.phase == "tester"
    assert saved.failed_checks == blocked.failed_checks == ("fixed",)
    assert entry.find_pilot_tester_run(task_id=_TASK) == state.test
    longer = replace(slow, timeout_seconds=180)
    for changed in (replace(slow, targets=(_TARGET + "::test_other",)), longer):
        with pytest.raises(TaskConflictError):
            _advance(event=replace(verify, checks=(*_CHECKS, changed)))
    assert _advance(event=verify) == blocked
    retry = PilotTestRetry(
        blocked_call_id=state.test.run.call_id, execution_stopped=True, recovery_verified=True
    )
    with pytest.raises(TaskConflictError, match="已确认失败"):
        _advance(event=Verify(run, (*_CHECKS, longer), _SCOPE, retry))
    with pytest.raises(TaskConflictError):
        _advance(event=Repair(run, True))
    with pytest.raises(TaskConflictError):
        return_codex_candidate(run=run, authorized=True, execution_stopped=True)
    assert _query() == saved and check.call_count == 2
    probe.assert_called_once()
    tester.assert_called_once()
    reviewer.assert_not_called()


def test_direct_resubmission_requires_latest_returned_call(
    developer_project: Path, developing: Development, monkeypatch: pytest.MonkeyPatch
) -> None:
    submit = partial(
        submit_codex_candidate,
        decision=developing.decision,
        manager_report=developing.manager_report,
        handoff=developing.handoff,
        authorized=True,
        execution_stopped=True,
    )
    tester = _fake_tester(monkeypatch, developer_project, fails=True)
    first = submit()
    current = first
    path = developer_project / dev._PATH
    for text in ("first revision", "second revision"):
        assert _advance(event=Verify(current, _CHECKS, _SCOPE)).phase == "repair"
        returned = _advance(event=Repair(current, True))
        assert returned.phase == "revising" and returned.run == current
        path.write_text(text, encoding="utf-8")
        with pytest.raises(TaskConflictError):
            submit()
        if current != first:
            with pytest.raises(TaskConflictError):
                submit(expected_call_id=first.call_id)
        assert _query() == returned and path.read_text(encoding="utf-8") == text
        updated = _advance(event=Submit(developing, True, current))
        assert updated.phase == "preflight" and updated.run and updated.run != current
        current = updated.run
    assert tester.call_count == 2


@pytest.mark.parametrize("outcome", ["failed", "passed", "timeout"])
def test_lifecycle_preserves_unknown_result(
    developer_project: Path,
    developing: Development,
    roles: tuple[Mock, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    from workbench.workflow.pilot_tester import claim_pilot_test_retry

    failed = outcome == "failed"
    timed_out = outcome == "timeout"
    candidate = _submit(developing)
    probe, _, reviewer = roles
    tester = _fake_tester(monkeypatch, developer_project, fails=failed)
    check = Mock(wraps=pilot_test_checks._PYTHON["pytest"])
    monkeypatch.setitem(pilot_test_checks._PYTHON, "pytest", check)
    native = tester.side_effect

    def lose_receipt(*args: object, **kwargs: object) -> None:
        native(*args, **kwargs)
        raise PilotNativeRunError("检查完成后未能核实角色退出")

    def report_timeout(
        task_id: str, *, run: PilotTesterRun, on_started: Callable[[], None], **_: object
    ) -> str:
        assert task_id == run.task_id == _TASK
        (mailbox,) = (developer_project / "output/tests").glob("pilot-sandbox-*")
        on_started()
        with redirect_stdout(StringIO()) as output:
            assert pilot_test_checks.main((mailbox.name, "fixed")) == 0
        assert output.getvalue() == "unverified\n"
        return dev._test_report(
            run, status="blocked", results=[{"check_id": "fixed", "outcome": "unverified"}]
        )

    if timed_out:
        check.side_effect = ToolError("timeout")
        tester.side_effect = report_timeout
    else:
        tester.side_effect = lose_receipt
    verify = Verify(candidate, _CHECKS, _SCOPE)
    pending = _advance(event=verify)
    state = pending.state
    assert state and state.test
    if timed_out:
        assert state.test.state == "blocked" and state.test.results == state.progress
        assert state.reason == "timeout" and state.recovery == "verify_recovery_and_budget"
        assert [item.reason for item in state.progress] == ["timeout"]
    else:
        assert state.test.state == "started" and state.test.results is None
        assert state.reason == "unknown" and state.recovery == "verify_original_call"
        assert [item.outcome for item in state.progress] == [outcome]
    assert not pending.failed_checks and not pending.defects
    assert _query().state == state
    with pytest.raises(TaskConflictError):
        _advance(event=Repair(candidate, True))
    assert _advance(event=verify).state == state
    probe.assert_called_once()
    tester.assert_called_once()
    reviewer.assert_not_called()
    check.assert_called_once()

    tester.side_effect = native
    check.side_effect = None
    checks = (replace(_CHECKS[0], timeout_seconds=180),) if timed_out else _CHECKS
    retry = PilotTestRetry(
        blocked_call_id=state.test.run.call_id,
        execution_stopped=True,
        recovery_verified=True,
        recover_interrupted=not timed_out,
    )

    def reject_direct_claim() -> bool:
        with pytest.raises(TaskConflictError, match="验收图"):
            claim_pilot_test_retry(
                developer_run=candidate,
                checks=checks,
                retry=retry,
                authorized=True,
                role_available=True,
            )
        assert _query().state == state
        return True

    reject_direct_claim()
    original = _waiting_ids(developer_project, "tester")
    assert len(original) == 1
    wrong = retry.model_copy(update={"blocked_call_id": "0" * 32})
    with pytest.raises(TaskConflictError):
        _advance(event=replace(verify, checks=checks, test_retry=wrong))
    assert _waiting_ids(developer_project, "tester") == original
    assert _query().state == state
    probe.side_effect = reject_direct_claim
    recovered = _advance(event=replace(verify, checks=checks, test_retry=retry))
    assert not _waiting_ids(developer_project, "tester")
    final = recovered.state
    assert recovered.run == candidate and final and final.test
    assert final.test.run != state.test.run and final.retry_of == state.test.run.call_id
    assert final.candidate_tree == state.candidate_tree
    if timed_out:
        assert final.test.results and final.test.results[0].timeout_seconds == 180
        assert check.call_count == 2
    else:
        assert final.test.results == state.progress
        check.assert_called_once()
    assert final.test.state == ("failed" if failed else "passed")
    assert recovered.phase == ("repair" if failed else "delivery")
    assert recovered.failed_checks == (("fixed",) if failed else ())
    archived = read_pilot_test_retry(final.test.run)
    assert archived and archived[0].run == state.test.run and archived[0].results == state.progress
    assert _query().state == final and probe.call_count == tester.call_count == 2
    assert reviewer.call_count == int(not failed)


@pytest.mark.parametrize("race", ["resubmit", "test_failed", "review_defects"])
def test_verification_cannot_follow_concurrent_resubmission(
    developer_project: Path,
    developing: Development,
    roles: tuple[Mock, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    race: str,
) -> None:
    from workbench.workflow import pilot_graph, pilot_lifecycle
    from workbench.workflow.pilot_quality_bridge import run_native_workflow

    run = _submit(developing)
    _, tester, reviewer = roles
    if race == "review_defects":
        passed_review = reviewer.side_effect

        def report_defect(*args: object, **kwargs: object) -> str:
            report = json.loads(passed_review(*args, **kwargs))
            report.update(status="defects", summary=f"{dev._PATH} | 第二段遗漏错误说明")
            return json.dumps(report)

        reviewer.side_effect = report_defect
    else:
        tester = _fake_tester(monkeypatch, developer_project, fails=True)

    if race == "resubmit":
        verify = Mock(wraps=run_native_workflow)
    else:
        verify = Mock(wraps=pilot_graph.run_quality_graph)

    def return_candidate(*args: object, **kwargs: object) -> object:
        original = verify(*args, **kwargs)
        assert original.status == ("review_defects" if race == "review_defects" else "failed")
        assert _advance(event=Repair(run, True)).phase == "revising"
        if race == "resubmit":
            (developer_project / dev._PATH).write_text("changed", encoding="utf-8")
            assert _advance(event=Submit(developing, True, run)).phase == "preflight"
        return original

    if race == "resubmit":
        monkeypatch.setattr(pilot_lifecycle, "run_native_workflow", return_candidate)
    else:
        monkeypatch.setattr(pilot_graph, "run_quality_graph", return_candidate)
    with pytest.raises(TaskConflictError, match="验收期间调用已变化"):
        _advance(event=Verify(run, _CHECKS, _SCOPE), tester_available=True)
    current = _query()
    if race == "resubmit":
        assert current.run and current.run != run and not current.failed_checks
    else:
        assert current.run == run and current.phase == "revising" and current.state
        assert current.state.reason == "codex_returned"
        assert current.state.recovery == "submit_new_candidate"
        assert current.failed_checks == (("fixed",) if race == "test_failed" else ())
        assert bool(current.defects) == (race == "review_defects")
    assert reviewer.call_count == int(race == "review_defects")
    tester.assert_called_once()


def test_codex_preflight_is_exclusive_and_failure_stays_bound(
    developer_project: Path,
    developing: Development,
    roles: tuple[Mock, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from workbench.agents.pilot_tester import PilotTestResult
    from workbench.workflow import pilot_quality, pilot_quality_bridge

    run = _submit(developing)
    original = _query().state
    assert original and original.candidate_tree
    checks = (
        PilotApprovedCheck("fixed", "pytest", (_TARGET + "::test_one",), before_tester_claim=True),
    )
    request = pilot_quality_bridge._Start(
        developer_run=run, checks=checks, authorized=True, tester_available=True
    ).model_dump_json()

    def reject_other_entries(reason: str) -> None:
        for native in (False, True):
            with pytest.raises(TaskConflictError, match=reason):
                pilot_quality_bridge.serve_pilot_quality(
                    StringIO(request + "\n"), StringIO(), native_tester=native
                )

    def fail_check(*args: object) -> PilotTestResult:
        reject_other_entries("已有直连验收")
        with pytest.raises(TaskConflictError, match="由验收图"):
            entry.claim_pilot_tester(
                developer_run=run,
                check_ids=("fixed",),
                checks=checks,
                authorized=True,
                role_available=True,
            )
        return PilotTestResult(check_id="fixed", outcome="failed")

    check = Mock(side_effect=fail_check)
    monkeypatch.setattr(pilot_quality, "_execute_check", check)
    result = _advance(event=Verify(run, checks, _SCOPE))
    assert result.phase == "revising" and result.failed_checks == ("fixed",)
    reject_other_entries("前置检查失败")
    saved = _query()
    assert saved.run == run and saved.phase == "revising" and saved.failed_checks == ("fixed",)
    state = entry.read_pilot_state(run)
    assert state == saved.state == result.state and state.candidate_tree == original.candidate_tree
    assert state.phase == "repair" and state.recovery == "submit_new_candidate"
    assert state.test is None and state.review is None
    (developer_project / dev._PATH).write_text("revision in progress", encoding="utf-8")
    assert _query() == saved and entry.read_pilot_state(run) == state
    check.assert_called_once()
    roles[1].assert_not_called()
    roles[2].assert_not_called()


def test_split_submit_cannot_return_another_revision(
    developer_project: Path, developing: Development, monkeypatch: pytest.MonkeyPatch
) -> None:
    from workbench.workflow import pilot_lifecycle

    tester = _fake_tester(monkeypatch, developer_project, fails=True)
    submit = Mock(wraps=submit_codex_candidate)

    def resubmit(**kwargs: object) -> PilotDeveloperRun:
        first: PilotDeveloperRun = submit(**kwargs)
        monkeypatch.setattr(pilot_lifecycle, "submit_codex_candidate", submit_codex_candidate)
        assert _advance(event=Verify(first, _CHECKS, _SCOPE)).phase == "repair"
        assert _advance(event=Repair(first, True)).phase == "revising"
        (developer_project / dev._PATH).write_text("another tree", encoding="utf-8")
        assert _advance(event=Submit(developing, True, first)).phase == "preflight"
        return first

    monkeypatch.setattr(pilot_lifecycle, "submit_codex_candidate", resubmit)
    with pytest.raises(TaskConflictError, match="验收期间调用已变化"):
        _advance(event=Submit(developing, True))
    assert _query().phase == "preflight"
    tester.assert_called_once()


@pytest.mark.parametrize("assertion", [True, False])
def test_missing_coverage_cannot_inherit_concurrent_preflight(
    developing: Development,
    roles: tuple[Mock, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    assertion: bool,
) -> None:
    from workbench.workflow import pilot_lifecycle
    from workbench.workflow.pilot_quality_bridge import run_native_workflow

    run = _submit(developing)
    probe, tester, reviewer = roles
    probe.return_value = assertion
    check = Mock(side_effect=ToolError("check_failed", "1 failed", 1))
    monkeypatch.setitem(pilot_test_checks._PYTHON, "pytest", check)

    def other_preflight(*args: object) -> object:
        monkeypatch.setattr(pilot_lifecycle, "run_native_workflow", run_native_workflow)
        early = replace(_CHECKS[0], targets=(_TARGET + "::test_one",), before_tester_claim=True)
        checks = (early,)
        second = _advance(event=Verify(run, checks, _SCOPE))
        assert second.phase == ("revising" if assertion else "preflight")
        return Mock(wraps=run_native_workflow)(*args)

    monkeypatch.setattr(pilot_lifecycle, "run_native_workflow", other_preflight)
    invalid = replace(_CHECKS[0], acceptance=("unapproved",))
    with pytest.raises(TaskConflictError, match="验收期间调用已变化"):
        _advance(event=Verify(run, (invalid,), _SCOPE))
    state = _query().state
    assert state and state.reason == ("failed" if assertion else "environment")
    assert check.call_count == int(assertion)
    probe.assert_called_once()
    tester.assert_not_called()
    reviewer.assert_not_called()


@pytest.mark.parametrize("later", ["delivery", "assertion", "timeout"])
def test_unclaimed_preflight_does_not_mix_later_receipts(
    developing: Development,
    roles: tuple[Mock, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    later: str,
) -> None:
    from workbench.workflow import pilot_lifecycle
    from workbench.workflow.pilot_quality_bridge import run_native_workflow

    run = _submit(developing)
    request = Verify(run, _CHECKS, _SCOPE)
    if later == "assertion":
        early = replace(_CHECKS[0], targets=(_TARGET + "::test_one",), before_tester_claim=True)
        request = replace(request, checks=(early,))
        check = Mock(side_effect=ToolError("check_failed", "1 failed", 1))
        monkeypatch.setitem(pilot_test_checks._PYTHON, "pytest", check)
    probe, tester, reviewer = roles
    verify = Mock(wraps=run_native_workflow)
    probe.return_value = False
    completed: list[pilot_lifecycle.LifecycleResult] = []

    def complete_concurrently(*args: object) -> object:
        original = verify(*args)
        pending = _query()
        assert (
            pending.phase == "preflight" and pending.state and pending.state.reason == "environment"
        )
        monkeypatch.setattr(pilot_lifecycle, "run_native_workflow", run_native_workflow)
        probe.return_value = "timeout" if later == "timeout" else True
        completed.append(_advance(event=request))
        return original

    monkeypatch.setattr(pilot_lifecycle, "run_native_workflow", complete_concurrently)
    with pytest.raises(TaskConflictError, match="验收期间调用已变化"):
        _advance(event=request)
    (second,) = completed
    current = _query()
    assert current.run == second.run == run and current.state == second.state
    assert probe.call_count == 2
    if later == "delivery":
        assert current.phase == second.phase == "delivery"
        tester.assert_called_once()
        reviewer.assert_called_once()
        return
    assert current.state and current.state.test is None and current.state.review is None
    tester.assert_not_called()
    reviewer.assert_not_called()
    if later == "assertion":
        check.assert_called_once()
        assert current.phase == second.phase == "revising"
        assert current.failed_checks == second.failed_checks == ("fixed",)
        assert current.state.phase == "repair" and current.state.recovery == "submit_new_candidate"
    else:
        assert current.phase == second.phase == "preflight" and not current.failed_checks
        assert current.state.reason == "timeout" and current.state.recovery == "verify_preflight"
