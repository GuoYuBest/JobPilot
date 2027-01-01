"""A2 同一隔离库重新读取混合返修。只认领核准原件，共用三轮额度。"""

import json
from pathlib import Path
from subprocess import TimeoutExpired
from unittest.mock import Mock

import pytest
import test_pilot_developer as dev
import test_pilot_mixed_recovery as mixed
from test_pilot_investigation import _mailbox_report, _report
from test_pilot_mixed_recovery import developer_project as developer_project
from test_pilot_mixed_recovery import fixed_tests as fixed_tests
from test_pilot_mixed_recovery import pilot as pilot
from test_pilot_mixed_recovery import ready as ready
from test_pilot_mixed_recovery import roles as roles
from test_pilot_repair import _STOP, _audit_report
from test_repair_evidence import _finding

from workbench.workflow import entry, pilot_test_checks
from workbench.workflow.pilot_developer import PilotDeveloperRun
from workbench.workflow.pilot_repair import PilotRepairLimitError
from workbench.workflow.pilot_review import (
    PilotReviewSnapshot,
    claim_pilot_review,
    find_pilot_review,
    record_pilot_review_returned,
    record_pilot_review_started,
)
from workbench.workflow.pilot_state import PilotState, read_pilot_state
from workbench.workflow.pilot_tester import PilotTesterRun
from workbench.workflow.repair_evidence import compare_repairs
from workbench.workflow.task_store import TaskConflictError, lock_task_store


def _claim(test: PilotTesterRun) -> PilotDeveloperRun:
    return entry.claim_pilot_repair(test_run=test, authorized=True, role_available=True)


def _submit(
    run: PilotDeveloperRun, test: PilotTesterRun, paths: tuple[str, ...], *ids: str
) -> None:
    investigation = _report(test.developer_call_id, *ids) if ids else None
    entry.record_pilot_developer_stage(
        run=run,
        status="ready",
        execution_stopped=True,
        report=dev._receipt(
            run,
            changed_paths=paths,
            investigation=investigation.model_dump() if investigation else None,
        ),
    )


def _retest(run: PilotDeveloperRun, *, fails: bool = False) -> PilotTesterRun:
    test = entry.claim_pilot_tester(
        developer_run=run,
        check_ids=("fixed", "other"),
        checks=mixed._CHECKS,
        authorized=True,
        role_available=True,
    )
    with pytest.MonkeyPatch.context() as settings:
        if fails:
            settings.setattr(
                pilot_test_checks,
                "_check_outcome",
                lambda root, check: "failed" if check.check_id == "other" else "passed",
            )
        with pilot_test_checks.open_pilot_test_checks(
            test, mixed._CHECKS, sandbox_mailbox=True
        ) as session:
            entry.record_pilot_tester_stage(run=test, status="started")
            session.activate()
            report = _mailbox_report(session.name, test)
    entry.record_pilot_tester_stage(
        run=test,
        status="failed" if fails else "passed",
        execution_stopped=True,
        report_origin_verified=True,
        verified_results=session.verified_results,
        report=report,
    )
    return test


def _audit(test: PilotTesterRun, status: str, summary: str) -> PilotReviewSnapshot:
    review, created = claim_pilot_review(test)
    assert created
    record_pilot_review_started(review.run)
    return record_pilot_review_returned(
        review.run, _audit_report(review.run, status=status, summary=summary)
    )


@pytest.fixture
def blocked(ready: PilotDeveloperRun, roles: tuple[Mock, Mock, Mock]) -> PilotState:
    return mixed._blocked(ready, roles[2])


def test_h2_restore_and_claim_once(
    blocked: PilotState, pilot: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert mixed._ask(blocked) == mixed._APPROVE
    task = blocked.developer_run.task_id
    state = read_pilot_state(blocked.developer_run, recorded_only=True)
    assert state.test and state.review and state.review == blocked.review
    assert (state.phase, state.reason, state.recovery) == (
        "repair",
        "repair_approved",
        "claim_approved_repair",
    )
    with monkeypatch.context() as foreign:
        foreign.setenv("CODEX_THREAD_ID", dev._TASK_ID)
        assert not entry.find_pilot_repair_history(task_id=task)
        with pytest.raises(PermissionError):
            _claim(state.test.run)
    for _ in range(2):
        with pytest.raises(TaskConflictError):
            mixed._ask(state)
    (saved,) = entry.find_pilot_repair_history(task_id=task)
    assert saved.state == "approved" and saved.round_number == 1 and saved.mixed
    assert saved.audit_call_id == state.review.run.call_id and saved.test_run == state.test.run
    assert saved.mixed.verification.detail == state.review.block_detail
    assert saved.mixed.verification.coverage == mixed._NOTE
    assert saved.mixed.obligations()["missing_tests"] == [
        {"criterion": "A2", "scenario": origin, "check_id": "other", "test": mixed._TESTS[1]}
        for origin in ("T2", "H4")
    ]
    run = _claim(saved.test_run)
    assert set(entry.verify_pilot_developer_launch(run=run, authorized=True)) == set(mixed._PATHS)
    with pytest.raises(TaskConflictError):
        _claim(saved.test_run)
    with pytest.raises(TaskConflictError):
        mixed._ask(blocked)
    (claimed,) = entry.find_pilot_repair_history(task_id=task)
    assert claimed == saved.model_copy(update={"state": "claimed", "repair_call_id": run.call_id})
    assert find_pilot_review(task, call_id=saved.audit_call_id) == blocked.review
    pilot.assert_called_once()


def test_h4_shared_quota(ready: PilotDeveloperRun, developer_project: Path, pilot: Mock) -> None:
    from test_pilot_mixed_delivery import _probe

    run, path = ready, developer_project / mixed._CODE[0]
    earlier = None
    for index in range(2):
        test = _retest(run, fails=index == 0)
        if not index:
            entry.review_pilot_test_failure(
                test_run=test, diagnosis="上界验证遗漏", authorized=True, execution_stopped=True
            )
        else:
            audit = _audit(test, "defects", f"{mixed._CODE[0]} | 下界错误")
            history_test = entry.find_pilot_tester_run(task_id=run.task_id)
            entry.review_pilot_audit_defect(
                test_run=test, review_run=audit.run, authorized=True, execution_stopped=True
            )
        run = _claim(test)
        entry.record_pilot_developer_stage(run=run, status="started")
        path.write_text(f"def accept(n): return n >= 0  # round {index}\n", encoding="utf-8")
        _submit(run, test, (mixed._CODE[0],), "D1" if index else "other")
        if index:
            assert history_test
            earlier = _finding(
                history_test, audit, run, _report(test.developer_call_id, "D1"), "D1"
            )
    test = _retest(run)
    blocked_review = _audit(test, "blocked", mixed._STANDARD)
    blocked_state = read_pilot_state(run)
    assert mixed._ask(blocked_state) == mixed._APPROVE
    run = _claim(test)
    entry.record_pilot_developer_stage(run=run, status="started")
    path.write_text("def accept(n): return n > 0\n", encoding="utf-8")
    (developer_project / mixed._CODE[1]).write_text(
        "def accept(n): return n < 10\n", encoding="utf-8"
    )
    target = developer_project / mixed._TESTS[1]
    original = target.read_text("utf-8")
    paths = (*mixed._CODE, mixed._TESTS[1])
    inside = "def test_upper(): assert accept(9)\n"
    outside = "def test_limit(): assert not accept(10)\n"
    for incomplete in (
        original + inside,
        original + outside,
        original + inside + "def test_again(): assert accept(9)\n",
        original + inside + 'def test_again(): assert accept(9), "boundary"\n',
        original + inside + "def test_again():\n    assert (accept( 9 ))\n",
        original + "def test_other(): assert accept(8)\ndef test_far(): assert not accept(11)\n",
        original + inside + "# assert not accept(10)\n",
        original + inside + "def helper(): assert not accept(10)\n",
        original.replace("assert accept(5)", "assert accept(9)") + outside,
        original + inside + "class TestDisabled:\n    __test__ = False\n"
        "    def test_limit(self): assert not accept(10)\n",
    ):
        target.write_text(incomplete, encoding="utf-8")
        with pytest.raises(TaskConflictError, match="场景断言"):
            _submit(run, test, paths, "D1")
        current = read_pilot_state(run)
        assert current.developer_run == run and current.developer_status == "started"
        assert current.candidate_tree is None and current.test is None
    target.write_text(
        original + "def test_upper():\n    assert accept(9)\n    assert not accept(10)\n",
        encoding="utf-8",
    )
    assert _probe(developer_project, mixed._TESTS[1]) == 0
    _submit(run, test, paths, "D1")
    assert earlier and blocked_state.test
    later = _finding(
        blocked_state.test, blocked_review, run, _report(test.developer_call_id, "D1"), "D1"
    )
    assert compare_repairs(earlier, later).relation == "related"
    fourth = _retest(run)
    _audit(fourth, "blocked", mixed._STANDARD)
    with pytest.raises(PilotRepairLimitError):
        mixed._ask(read_pilot_state(run))
    with pytest.raises(TaskConflictError):
        _claim(fourth)
    history = entry.find_pilot_repair_history(task_id=run.task_id)
    assert [r.round_number for r in history] == [1, 2, 3] and pilot.call_count == 3
    assert [bool(r.mixed) for r in history] == [False, False, True]
    assert history[-1].repair_call_id == run.call_id and history[-1].test_run == test


@pytest.mark.parametrize("stop", [False, True])
def test_h5_uncertain_or_stop(blocked: PilotState, pilot: Mock, stop: bool) -> None:
    task = blocked.developer_run.task_id
    if stop:
        pilot.return_value = _STOP.model_copy(update={"task_id": task})
        assert mixed._ask(blocked).action == "stop"
    else:
        pilot.side_effect = TimeoutExpired("fixture", 1)
        with pytest.raises(TimeoutExpired):
            mixed._ask(blocked)
    state = read_pilot_state(blocked.developer_run, recorded_only=True)
    assert state.test and state.review == blocked.review
    assert state.reason == ("repair_stopped" if stop else "decision_pending")
    assert state.recovery == (None if stop else "verify_original_call")
    with pytest.raises(TaskConflictError):
        mixed._ask(state)
    with pytest.raises(TaskConflictError):
        _claim(state.test.run)
    (saved,) = entry.find_pilot_repair_history(task_id=task)
    assert saved.state == ("stopped" if stop else "reserved")
    assert saved.mixed and not saved.repair_call_id and saved.test_run == state.test.run
    pilot.assert_called_once()


@pytest.mark.parametrize("change", ["version", "workspace", "add", "replace"])
def test_t4_approval_never_follows_drift(
    blocked: PilotState, developer_project: Path, pilot: Mock, change: str
) -> None:
    assert mixed._ask(blocked) == mixed._APPROVE
    assert blocked.review and blocked.review.block_detail
    detail = blocked.review.block_detail.model_dump(mode="json")
    if change == "workspace":
        (developer_project / mixed._CODE[0]).write_text("drift", encoding="utf-8")
    elif change == "version":
        with lock_task_store() as db, db:
            db.execute("UPDATE pilot_audit_history SET candidate_tree=?", ("f" * 40,))
    else:
        if change == "add":
            detail["mixed"][1].update(mixed._SECOND)
        else:
            detail["mixed"][0].update(path=mixed._CODE[1], summary="第1行另一处错误")
        with lock_task_store() as db, db:
            db.execute("UPDATE pilot_audit_history SET block_detail=?", (json.dumps(detail),))
        assert (
            read_pilot_state(blocked.developer_run, recorded_only=True).recovery == "manual_check"
        )
    (saved,) = entry.find_pilot_repair_history(task_id=blocked.developer_run.task_id)
    assert saved.mixed and saved.mixed.verification.detail == blocked.review.block_detail
    assert saved.state == "approved" and saved.mixed.verification.coverage == mixed._NOTE
    with pytest.raises(mixed._REJECT):
        _claim(saved.test_run)
    assert entry.find_pilot_repair_history(task_id=saved.test_run.task_id) == (saved,)
    assert entry.find_pilot_developer_run(task_id=saved.test_run.task_id) == blocked.developer_run
    pilot.assert_called_once()


def test_t4_reserved_payload_must_match_at_decision(blocked: PilotState, pilot: Mock) -> None:
    def alter(*args: object, **kwargs: object) -> object:
        with lock_task_store() as db, db:
            db.execute("UPDATE pilot_repair_runs SET mixed=NULL")
        return mixed._APPROVE

    pilot.side_effect = alter
    with pytest.raises(TaskConflictError):
        mixed._ask(blocked)
    (saved,) = entry.find_pilot_repair_history(task_id=blocked.developer_run.task_id)
    assert saved.state == "reserved"
    with pytest.raises(TaskConflictError):
        _claim(saved.test_run)
    pilot.assert_called_once()


def test_t4_launch_keeps_claim_if_archive_is_lost(blocked: PilotState, pilot: Mock) -> None:
    assert mixed._ask(blocked) == mixed._APPROVE and blocked.test
    run = _claim(blocked.test.run)
    with lock_task_store() as db, db:
        db.execute("UPDATE pilot_repair_runs SET mixed=NULL")
    with pytest.raises(TaskConflictError, match="归档"):
        entry.verify_pilot_developer_launch(run=run, authorized=True)
    with pytest.raises(TaskConflictError, match="归档"):
        entry.record_pilot_developer_stage(run=run, status="started")
    assert read_pilot_state(run).developer_status == "claimed"
    pilot.assert_called_once()
