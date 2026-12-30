"""核对首次规划、项目经理回执和批准在同号任务上的签收顺序。"""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from subprocess import CalledProcessError, TimeoutExpired
from threading import Event
from unittest.mock import Mock

import pytest
from test_development import cli as cli
from test_pilot_developer import _DISPATCH, _FINISH, _MANAGER, _OTHER, _OWNER, _SUBMISSION, _TASK_ID

from workbench.agents.pilot import PilotDecision
from workbench.workflow import entry, pilot_developer, pilot_submissions
from workbench.workflow.intent.task_state import (
    MonitoringInterruptedError,
    TaskCancelledError,
    TaskPersistenceError,
    UnconfirmedResultError,
)
from workbench.workflow.pilot_lifecycle import run_pilot_lifecycle
from workbench.workflow.pilot_submissions import (
    read_planning_step,
    record_pilot_planning_status,
    reserve_pilot_submission,
)
from workbench.workflow.task_store import TaskConflictError, lock_task_store, read_task_store


@pytest.fixture
def pilot(cli: Mock, monkeypatch: pytest.MonkeyPatch) -> Mock:
    monkeypatch.setenv("CODEX_THREAD_ID", _OWNER)
    model = Mock(return_value=_DISPATCH)
    monkeypatch.setattr(entry, "_invoke_pilot", model)
    return model


def _begin() -> PilotDecision | entry.PilotSubmission:
    return entry.begin_pilot_planning("首次目标", task_id=_TASK_ID, submission_id=_SUBMISSION)


def _review(dispatch: PilotDecision = _DISPATCH) -> PilotDecision:
    return entry.review_pilot_manager("复核要求", dispatch=dispatch, report=_MANAGER)


def _step() -> str | None:
    with read_task_store() as db:
        assert db is not None
        return read_planning_step(db, _TASK_ID)


@pytest.mark.parametrize(
    ("action", "step"), [("clarify", "clarify"), ("stop", "stop"), ("finish", "stop")]
)
def test_only_first_plan_can_reach_the_manager(pilot: Mock, action: str, step: str) -> None:
    pilot.return_value = _DISPATCH.model_copy(update={"action": action})
    assert _begin() == pilot.return_value
    assert _step() == step
    with pytest.raises(TaskConflictError):
        _review()
    assert isinstance(_begin(), entry.PilotSubmission)
    pilot.assert_called_once()


def test_only_original_dispatch_and_owner_can_reserve_review(
    pilot: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(TaskConflictError):
        _review()
    assert _begin() == _DISPATCH
    with monkeypatch.context() as foreign:
        foreign.setenv("CODEX_THREAD_ID", _OTHER)
        with pytest.raises(PermissionError):
            _review()
    with pytest.raises(TaskConflictError):
        _review(_DISPATCH.model_copy(update={"reason": "改写决定"}))
    with pytest.raises(ValueError, match="任务编号"):
        entry.review_pilot_manager(
            "要求", dispatch=_DISPATCH, report=_MANAGER.replace(_TASK_ID, _OTHER)
        )
    with pytest.raises(ValueError, match="Pilot 输入"):
        entry.review_pilot_manager(" ", dispatch=_DISPATCH, report=_MANAGER)
    assert _step() == "manager"
    pilot.assert_called_once()
    pilot.return_value = _FINISH
    assert _review() == _FINISH
    assert _step() == "finish"
    with pytest.raises(TaskConflictError):
        entry.review_pilot_manager("重发", dispatch=_DISPATCH, report=None)
    assert pilot.call_count == 2
    with read_task_store() as db:
        assert db is not None
        assert db.execute("SELECT state, decision_digest FROM pilot_developer_runs").fetchall() == [
            ("approved", pilot_developer._digest(_FINISH))
        ]


def test_duplicate_acceptance_is_rejected_before_review_and_can_be_corrected(
    pilot: Mock, tmp_path: Path
) -> None:
    assert _begin() == _DISPATCH
    pilot.return_value = _FINISH
    report = json.loads(_MANAGER)
    report["acceptance"].append(f" {report['acceptance'][0]} ")
    with pytest.raises(ValueError, match="验收项重复"):
        entry.review_pilot_manager("复核要求", dispatch=_DISPATCH, report=json.dumps(report))
    assert "pilot.manager.invalid" in (tmp_path / "llm.jsonl").read_text("utf-8")
    assert _step() == "manager"
    pilot.assert_called_once()
    assert _review() == _FINISH
    assert _step() == "finish" and pilot.call_count == 2


@pytest.mark.parametrize("action", ["stop", "clarify"])
def test_closed_review_cannot_be_replaced_with_approval(pilot: Mock, action: str) -> None:
    assert _begin() == _DISPATCH
    pilot.return_value = _FINISH.model_copy(update={"action": action})
    assert _review().action == action
    pilot.return_value = _FINISH
    with pytest.raises(TaskConflictError):
        _review()
    assert _step() == action and pilot.call_count == 2
    with read_task_store() as db:
        assert db is not None and not pilot_developer._has_runs(db)


def test_concurrent_manager_review_is_claimed_before_model_call(pilot: Mock) -> None:
    assert _begin() == _DISPATCH
    entered, finish = Event(), Event()

    def review_once(*args: object, **kwargs: object) -> PilotDecision:
        entered.set()
        assert finish.wait(timeout=10)
        return _FINISH

    pilot.side_effect = review_once
    with ThreadPoolExecutor(max_workers=1) as executor:
        review = executor.submit(_review)
        try:
            assert entered.wait(timeout=10)
            assert _step() == "reviewing"
            assert isinstance(_begin(), entry.PilotSubmission)
            with pytest.raises(TaskConflictError):
                _review()
        finally:
            finish.set()
        assert review.result(timeout=10) == _FINISH
    assert _step() == "finish" and pilot.call_count == 2


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        ("{}", "格式无效"),
        (_FINISH.model_copy(update={"task_id": _OTHER}).model_dump_json(), "任务编号不一致"),
        (_DISPATCH.model_dump_json(), "复核动作"),
    ],
)
def test_invalid_review_is_persisted_without_approval_or_replay(
    cli: Mock, monkeypatch: pytest.MonkeyPatch, reply: str, message: str
) -> None:
    invoke = Mock(side_effect=[_DISPATCH.model_dump_json(), reply])
    monkeypatch.setattr(entry, "invoke_role", invoke)
    assert _begin() == _DISPATCH
    with pytest.raises(ValueError, match=message):
        _review()
    restored = run_pilot_lifecycle(task_id=_TASK_ID, submission_id=_SUBMISSION)
    assert restored.phase == "review_failed" and restored.decision is None
    with read_task_store() as db:
        assert db is not None and not pilot_developer._has_runs(db)
        assert db.execute("SELECT review_digest FROM pilot_planning").fetchall() == [(None,)]
    with pytest.raises(TaskConflictError):
        _review()
    assert invoke.call_count == 2


@pytest.mark.parametrize("error", [CalledProcessError(1, "fixture"), RuntimeError("模拟轮次失败")])
def test_confirmed_review_process_error_closes_claim(pilot: Mock, error: Exception) -> None:
    assert _begin() == _DISPATCH
    pilot.side_effect = error
    with pytest.raises(type(error)):
        _review()
    assert _step() == "review_failed"
    with pytest.raises(TaskConflictError):
        _review()
    assert pilot.call_count == 2


def test_review_failure_write_error_preserves_original_error_and_claim(pilot: Mock) -> None:
    assert _begin() == _DISPATCH
    with lock_task_store() as db:
        db.execute(
            "CREATE TRIGGER reject_failure BEFORE UPDATE ON pilot_planning "
            "WHEN NEW.review_status='review_failed' BEGIN SELECT RAISE(ABORT, 'fixture'); END"
        )
    pilot.side_effect = ValueError("模拟复核错误")
    with pytest.raises(ValueError, match="模拟复核错误") as failure:
        _review()
    assert failure.value.__notes__ == ["Pilot 复核失败状态未确认登记"]
    assert _step() == "reviewing"
    with pytest.raises(TaskConflictError):
        _review()
    assert pilot.call_count == 2


@pytest.mark.parametrize(
    "error",
    [
        TimeoutExpired("fixture", 1),
        TimeoutError(),
        UnconfirmedResultError(),
        MonitoringInterruptedError(),
        TaskCancelledError(),
        TaskPersistenceError(),
    ],
)
def test_unknown_review_never_reinvokes_model(pilot: Mock, error: Exception) -> None:
    assert _begin() == _DISPATCH
    pilot.side_effect = error
    with pytest.raises(type(error)):
        _review()
    with pytest.raises(TaskConflictError):
        _review()
    assert _step() == "reviewing" and pilot.call_count == 2


def test_first_dispatch_is_atomic_with_status(pilot: Mock) -> None:
    with lock_task_store() as db:
        pilot_submissions._create_planning(db)
        db.execute(
            "CREATE TRIGGER reject_dispatch BEFORE INSERT ON pilot_planning "
            "BEGIN SELECT RAISE(ABORT, 'fixture'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        _begin()
    original = _begin()
    assert isinstance(original, entry.PilotSubmission)
    assert original.planning_status == "unconfirmed" and _step() is None
    with pytest.raises(TaskConflictError):
        _review()
    pilot.assert_called_once()


def test_approval_write_failure_leaves_review_unconfirmed(pilot: Mock) -> None:
    assert _begin() == _DISPATCH
    pilot.return_value = _FINISH
    with lock_task_store() as db:
        pilot_developer._create_runs(db)
        db.execute(
            "CREATE TRIGGER reject_approval BEFORE INSERT ON pilot_developer_runs "
            "BEGIN SELECT RAISE(ABORT, 'fixture'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        _review()
    assert _step() == "reviewing"
    with read_task_store() as db:
        assert db is not None
        assert not db.execute("SELECT 1 FROM pilot_developer_runs").fetchone()
    with pytest.raises(TaskConflictError):
        _review()
    assert pilot.call_count == 2


@pytest.mark.parametrize("phase", ["stop", "clarify", "review_failed", "reviewing"])
def test_legacy_submission_restores_actual_review_without_dispatch(pilot: Mock, phase: str) -> None:
    assert reserve_pilot_submission(_OWNER, _SUBMISSION, _TASK_ID) is None
    record_pilot_planning_status(_OWNER, _TASK_ID, "decision_recorded")
    assert run_pilot_lifecycle(task_id=_TASK_ID, submission_id=_SUBMISSION).phase == "unconfirmed"
    if phase in ("stop", "clarify"):
        pilot.return_value = _FINISH.model_copy(update={"action": phase})
        assert _review().action == phase
    else:
        error = ValueError() if phase == "review_failed" else UnconfirmedResultError()
        pilot.side_effect = error
        with pytest.raises(type(error)):
            _review()
    restored = run_pilot_lifecycle(task_id=_TASK_ID, submission_id=_SUBMISSION)
    assert restored.phase == phase and restored.decision is None
    with pytest.raises(TaskConflictError):
        _review()
    pilot.assert_called_once()


def test_legacy_submission_has_no_invented_dispatch_or_repeat_approval(pilot: Mock) -> None:
    assert reserve_pilot_submission(_OWNER, _SUBMISSION, _TASK_ID) is None
    record_pilot_planning_status(_OWNER, _TASK_ID, "decision_recorded")
    assert _step() is None
    assert isinstance(_begin(), entry.PilotSubmission)
    pilot.return_value = _FINISH
    assert _review() == _FINISH
    assert _step() == "finish"
    restored = run_pilot_lifecycle(task_id=_TASK_ID, submission_id=_SUBMISSION)
    assert restored.phase == "approved" and restored.decision is None
    # 部署前可能已有批准，却没有新的规划表。旧批准也不能覆盖或删除。
    with lock_task_store() as db:
        assert db.execute("SELECT initial_action FROM pilot_planning").fetchall() == [(None,)]
        db.execute("DROP TABLE pilot_planning")
    with pytest.raises(TaskConflictError):
        _review()
    with read_task_store() as db:
        assert db is not None
        assert db.execute("SELECT state FROM pilot_developer_runs").fetchall() == [("approved",)]
        assert read_planning_step(db, _TASK_ID) is None
    pilot.assert_called_once()
