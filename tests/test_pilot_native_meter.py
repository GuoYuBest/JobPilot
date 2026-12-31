"""A1 在隔离的真实认领、签收和返修记录上核对原生调用归属。"""

import json
import shutil
from pathlib import Path
from unittest.mock import Mock

import pytest
import test_pilot_coverage_revision as coverage
import test_pilot_developer as dev
import test_pilot_lifecycle as flow
from test_pilot_coverage_revision import _CHECKS, _NOTE
from test_pilot_coverage_revision import fixed_tests as fixed_tests
from test_pilot_developer import developer_project as developer_project
from test_pilot_graph import roles as roles
from test_pilot_investigation import _mailbox_report, _ready, _report
from test_pilot_lifecycle import approved as approved
from test_pilot_lifecycle import pilot as pilot
from test_pilot_repair import _REPAIR, _audit_report, _ready_repair
from test_pilot_test_retry import _blocked_run, _retry
from test_pilot_workflow import _TARGET

from workbench.agents.pilot_tester import PilotTestResult
from workbench.workflow import entry, pilot_coverage, pilot_developer, pilot_test_checks
from workbench.workflow.pilot_developer import PilotDeveloperRun
from workbench.workflow.pilot_lifecycle import Development
from workbench.workflow.pilot_native_run import _approved_context, _meter_fields, _native_round
from workbench.workflow.pilot_repair import PilotRepairLimitError
from workbench.workflow.pilot_review import (
    claim_pilot_review,
    record_pilot_review_returned,
    record_pilot_review_started,
)
from workbench.workflow.pilot_state import PilotState, read_pilot_state
from workbench.workflow.pilot_supplement import record_review_note
from workbench.workflow.task_store import TaskConflictError, lock_task_store


def _check_origin(state: PilotState, number: int, revision: int) -> None:
    assert state.test and state.test.state == "passed"
    developer, test = state.developer_run, state.test.run
    assert developer.task_id == test.task_id
    assert developer.call_id == test.developer_call_id
    expected = {"native_round": number, "native_revision": revision}
    assert _meter_fields(developer) == expected
    assert _meter_fields(test) == expected | {"native_attempt": 0}
    assert _native_round(test) == _native_round(developer) == state.repair_round == number
    assert len(entry.find_pilot_repair_history(task_id=test.task_id)) == number


def _test_candidate(run: PilotDeveloperRun, *, needs_coverage: bool) -> PilotState:
    test = entry.claim_pilot_tester(
        developer_run=run,
        checks=_CHECKS,
        check_ids=tuple(check.check_id for check in _CHECKS),
        authorized=True,
        role_available=True,
    )
    with pilot_test_checks.open_pilot_test_checks(test, _CHECKS, sandbox_mailbox=True) as session:
        entry.record_pilot_tester_stage(run=test, status="started")
        session.activate()
        report = _mailbox_report(session.name, test)
    entry.record_pilot_tester_stage(
        run=test,
        status="passed",
        execution_stopped=True,
        report_origin_verified=True,
        report=report,
        verified_results=session.verified_results,
    )
    audit, created = claim_pilot_review(test)
    assert created
    record_pilot_review_started(audit.run)
    summary = "missing_test | A1" if needs_coverage else f"{dev._PATH} | 说明遗漏"
    status = "blocked" if needs_coverage else "defects"
    record_pilot_review_returned(
        audit.run, _audit_report(audit.run, status=status, summary=summary)
    )
    return read_pilot_state(run)


def _claim_coverage(state: PilotState, index: int) -> PilotDeveloperRun:
    assert state.review and state.review.state == "blocked"
    note = _NOTE.model_copy(update={"reference": f"{index:064x}"})
    record_review_note(state.review.run, note, authorized=True)
    run = coverage._claim(state, state.review.run, note.reference)
    assert entry.verify_pilot_developer_launch(run=run, authorized=True) == (_TARGET,)
    return run


def _review_defect(state: PilotState) -> None:
    assert state.test and state.review and state.review.state == "defects"
    entry.review_pilot_audit_defect(
        test_run=state.test.run,
        review_run=state.review.run,
        authorized=True,
        execution_stopped=True,
    )


@pytest.mark.parametrize("approved", [_CHECKS], indirect=True)
def test_origin_coverage_and_three_repairs(
    developer_project: Path,
    roles: tuple[Mock, Mock, Mock],
    approved: Development,
    pilot: Mock,
    fixed_tests: Mock,
) -> None:
    """H1 T1 补测与独测各有新调用，三轮后仍可补测，不能再自动返修。"""
    _, state = coverage._start(approved, developer_project, roles[2], True)
    pilot.side_effect = None
    pilot.return_value = _REPAIR.model_copy(update={"task_id": flow._TASK})
    _check_origin(state, 0, 0)
    assert state.test
    calls = {state.developer_run.call_id, state.test.run.call_id}
    for number, count in enumerate((1, 0, 2, 2)):
        if number:
            assert state.test
            _review_defect(state)
            repaired = entry.claim_pilot_repair(
                test_run=state.test.run, authorized=True, role_available=True
            )
            entry.record_pilot_developer_stage(run=repaired, status="started")
            (developer_project / dev._PATH).write_text(f"candidate {number}", encoding="utf-8")
            _ready(repaired, _report(state.developer_run.call_id, "D1"))
            state = _test_candidate(repaired, needs_coverage=bool(count))
            _check_origin(state, number, 0)
            assert state.test
            calls.update((repaired.call_id, state.test.run.call_id))
        for version in range(1, count + 1):
            revised = _claim_coverage(state, number * 10 + version)
            assert revised.task_id == flow._TASK
            assert _meter_fields(revised) == {"native_round": number, "native_revision": version}
            entry.record_pilot_developer_stage(run=revised, status="started")
            (developer_project / _TARGET).write_text(
                coverage._TEST + f"\n# {number}.{version}\n", encoding="utf-8"
            )
            _ready_repair(revised, (_TARGET,))
            state = _test_candidate(revised, needs_coverage=version < count)
            _check_origin(state, number, version)
            assert state.test
            calls.update((revised.call_id, state.test.run.call_id))
    assert len(calls) == 18 and fixed_tests.call_count == 18
    log = (developer_project.parent / "llm.jsonl").read_text("utf-8")
    assert log.count('"pilot.coverage.claimed"') == 5
    assert all(call not in log for call in calls)
    with pytest.raises(PilotRepairLimitError):
        _review_defect(state)
    assert read_pilot_state(state.developer_run).repair_round == 3


@pytest.mark.parametrize("approved", [_CHECKS], indirect=True)
def test_origin_rejects_foreign_and_unbound_receipts(
    developer_project: Path,
    roles: tuple[Mock, Mock, Mock],
    approved: Development,
    fixed_tests: Mock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """T2 同库两个隔离项目都在首轮待补测。串号和独测缺失调用关联不能签收。"""
    other_root = shutil.copytree(developer_project, developer_project.parent / "other")
    _, first = coverage._start(approved, developer_project, roles[2], True)
    current = _claim_coverage(first, 10)
    with monkeypatch.context() as other:
        other.setattr(pilot_developer, "_ROOT", other_root)
        other.setattr(flow, "_TASK", dev._TASK_ID)
        other.setattr(flow, "_APPROVAL", dev._approve())
        handoff = flow._designed_handoff(dev._MANAGER, checks=_CHECKS)
        assert handoff.matrix
        paths = (dev._PATH, coverage._OTHER, _TARGET)
        matrix = handoff.matrix.model_copy(update={"check_ids": ("other", "fixed", "fixed")})
        start = entry.claim_pilot_developer(
            decision=dev._FINISH,
            manager_report=dev._MANAGER,
            authorized=True,
            allowed_paths=paths,
            role_available=True,
            handoff=handoff.model_copy(update={"matrix": matrix, "allowed_paths": paths}),
        )
        entry.record_pilot_developer_stage(run=start, status="started")
        (other_root / dev._PATH).write_text("candidate", encoding="utf-8")
        dev._status(start, "ready")
        second = _test_candidate(start, needs_coverage=True)
        other.setattr(pilot_coverage, "log_pilot_stage", Mock(side_effect=RuntimeError()))
        foreign = _claim_coverage(second, 20)
        assert "未确认补测计量阶段日志写入" in capsys.readouterr().err
    assert current.task_id != foreign.task_id
    entry.record_pilot_developer_stage(run=current, status="started")
    with pytest.raises(ValueError):
        entry.record_pilot_developer_stage(
            run=current,
            status="ready",
            execution_stopped=True,
            report=dev._receipt(foreign, changed_paths=[_TARGET]),
        )
    wrong = current.model_copy(update={"call_id": foreign.call_id})
    assert not _meter_fields(wrong) and _native_round(wrong) is None
    with pytest.raises((PermissionError, TaskConflictError)):
        _approved_context(current.task_id, "developer", wrong, None)
    (developer_project / _TARGET).write_text(coverage._TEST + "\n# new\n", encoding="utf-8")
    _ready_repair(current, (_TARGET,))
    test = entry.claim_pilot_tester(
        developer_run=current,
        checks=_CHECKS,
        check_ids=("fixed", "other"),
        authorized=True,
        role_available=True,
    )
    unbound = test.model_copy(update={"developer_call_id": "0" * 32})
    assert not _meter_fields(unbound) and _native_round(unbound) is None
    with pytest.raises(TaskConflictError):
        _approved_context(current.task_id, "tester", unbound, None)
    entry.record_pilot_tester_stage(run=test, status="started")
    verified = tuple(PilotTestResult(check_id=name, outcome="passed") for name in test.check_ids)
    report = json.loads(dev._test_report(test, results=[item.model_dump() for item in verified]))
    del report["developer_call_id"]
    with pytest.raises(ValueError):
        entry.record_pilot_tester_stage(
            run=test,
            status="passed",
            report=json.dumps(report),
            execution_stopped=True,
            report_origin_verified=True,
            verified_results=verified,
        )
    retained = entry.find_pilot_tester_run(task_id=current.task_id)
    assert retained and retained.run == test and retained.state == "started"
    assert read_pilot_state(current).repair_round == read_pilot_state(foreign).repair_round == 0
    with lock_task_store() as db, db:
        db.execute(
            "UPDATE pilot_coverage_revisions SET source_call=? WHERE task_id=?",
            (current.call_id, current.task_id),
        )
    assert not _meter_fields(current) and not _meter_fields(test)
    with lock_task_store() as db, db:
        db.execute(
            "UPDATE pilot_coverage_revisions SET original_test='{}' WHERE task_id=?",
            (current.task_id,),
        )
    assert not _meter_fields(current) and not _meter_fields(test)


def test_origin_distinguishes_technical_retry(developer_project: Path) -> None:
    development, blocked = _blocked_run(developer_project)
    first = _meter_fields(blocked)
    assert first == {"native_round": 0, "native_revision": 0, "native_attempt": 0}
    retried = _retry(development, blocked)
    assert retried.call_id != blocked.call_id
    assert _meter_fields(retried) == first | {"native_attempt": 1}
    assert not _meter_fields(blocked)
    assert read_pilot_state(development).repair_round == 0
    with lock_task_store() as db, db:
        db.execute(
            "UPDATE pilot_test_retries SET retry_call_id=? WHERE task_id=?",
            (blocked.call_id, retried.task_id),
        )
    assert not _meter_fields(retried)
    with lock_task_store() as db, db:
        db.execute(
            "UPDATE pilot_test_retries SET retry_call_id=?,original_snapshot='{}' WHERE task_id=?",
            (retried.call_id, retried.task_id),
        )
    assert not _meter_fields(retried)
