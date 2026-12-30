"""跨 Python 进程读取真实的研发图等待点，角色和宿主身份均使用隔离夹具。"""

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import Mock

import pytest
import test_pilot_developer as dev
from langgraph.checkpoint.base import CheckpointTuple
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Interrupt
from test_pilot_lifecycle import (
    _APPROVAL,
    _CHECKS,
    _DISPATCH,
    _REPORT,
    _TASK,
    _advance,
    _designed_handoff,
    _query,
    _submit,
)
from test_pilot_lifecycle import approved as approved
from test_pilot_lifecycle import developer_project as developer_project
from test_pilot_lifecycle import developing as developing
from test_pilot_lifecycle import pilot as pilot
from test_pilot_lifecycle import roles as roles
from test_pilot_workflow import _SCOPE

from backend import config
from workbench.agents.pilot import PilotDecision
from workbench.workflow import entry, pilot_developer, pilot_lifecycle, task_store
from workbench.workflow.pilot_lifecycle import (
    Development,
    ManagerReturn,
    PilotHandoffError,
    PlanRequest,
    Verify,
)
from workbench.workflow.task_store import TaskConflictError
from workbench.workflow.workspace_write import _lock_workspace

_PLAN = PlanRequest("fixture-private-request")
_SUMMARY = "fixture-private-manager-report"
_MANAGER = json.dumps(json.loads(_REPORT) | {"summary": _SUMMARY})
_RETURN = ManagerReturn(_PLAN.text, _DISPATCH, _MANAGER)


@pytest.fixture
def waiting(pilot: Mock, tmp_path: Path) -> Path:
    assert _advance(event=_PLAN).decision == _DISPATCH
    path = tmp_path / "tasks.graph.sqlite3"
    assert path.is_file()
    return path


def _read_wait(path: Path, phase: str) -> tuple[CheckpointTuple, str]:
    with SqliteSaver.from_conn_string(str(path)) as saver:
        history = list(saver.list(None))
    # 检查全部历史状态、元数据和待写入值，不能只检查最后一次返回的路由。
    serialized = repr(history)
    assert _PLAN.text not in serialized and _SUMMARY not in serialized
    (waiting,) = [
        (point, writer)
        for point in history
        for writer, channel, value in point.pending_writes or ()
        if channel == "__interrupt__"
        and isinstance(value[0], Interrupt)
        and value[0].value == phase
    ]
    point, _ = waiting
    assert not any(child.parent_config == point.config for child in history)
    assert not any(channel == "__resume__" for _, channel, _ in point.pending_writes or ())
    return waiting


def _resume_manager(root: Path) -> None:
    """子进程只允许复核一次经理回执，不允许重发首次规划或启动验收。"""
    settings = config.DevelopmentSettings(
        enabled=True,
        allow_writes=True,
        logging=config.DevelopmentLogSettings(directory=root.parent),
    )
    review = Mock(return_value=_APPROVAL)
    forbidden = Mock(side_effect=AssertionError("禁止再次派发"))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(config, "_development", settings)
        patch.setattr(task_store, "_get_task_path", lambda: root.parent / "tasks.sqlite3")
        patch.setattr(pilot_developer, "_ROOT", root)
        patch.setattr(entry, "begin_pilot_planning", forbidden)
        patch.setattr(pilot_lifecycle, "run_native_workflow", forbidden)
        patch.setattr(entry, "_invoke_pilot", review)
        result = _advance(event=_RETURN)
        assert result.phase == "approved" and result.decision == _APPROVAL
        forbidden.assert_not_called()
        review.assert_called_once()
        assert review.call_args.kwargs["manager"].summary == _SUMMARY
        assert review.call_args.kwargs["task_id"] == _TASK


def test_manager_return_resumes_original_interrupt_in_new_process(
    waiting: Path, developer_project: Path, pilot: Mock, roles: tuple[Mock, Mock, Mock]
) -> None:
    previous, writer = _read_wait(waiting, "manager")
    env = {
        key: os.environ[key]
        for key in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR")
        if key in os.environ
    } | {"CODEX_THREAD_ID": dev._OWNER}
    script = """
import sys
from pathlib import Path
sys.path.insert(0, "tests")
from test_pilot_checkpoints import _resume_manager
_resume_manager(Path(sys.argv[1]))
"""
    subprocess.run(
        [sys.executable, "-c", script, str(developer_project)],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        timeout=30,
    )
    assert _query().phase == "approved"
    with SqliteSaver.from_conn_string(str(waiting)) as saver:
        consumed = saver.get_tuple(previous.config)
        assert consumed and consumed.pending_writes
        assert (writer, "__resume__", ["review_plan"]) in consumed.pending_writes
    _read_wait(waiting, "approved")
    handoff = _designed_handoff(_MANAGER).model_copy(update={"goal": _SUMMARY})
    assert _advance(event=Development(_APPROVAL, _MANAGER, handoff)).phase == "developing"
    _read_wait(waiting, "developing")
    pilot.assert_called_once()
    for role in roles:
        role.assert_not_called()


def test_query_and_rejected_events_leave_wait_untouched(
    waiting: Path, pilot: Mock, monkeypatch: pytest.MonkeyPatch, roles: tuple[Mock, Mock, Mock]
) -> None:
    previous = _read_wait(waiting, "manager")
    with (
        closing(sqlite3.connect(task_store._get_task_path())) as tasks,
        closing(sqlite3.connect(waiting)) as checkpoints,
    ):
        stores = (tasks, checkpoints)
        versions = [db.execute("PRAGMA data_version").fetchone() for db in stores]
        assert _query().phase == "manager"
        with pytest.raises(PermissionError):
            _query(event=_RETURN)
        with pytest.raises(TaskConflictError):
            _advance(event=_RETURN, submission_id=dev._SUBMISSION)
        with pytest.raises(TaskConflictError):
            _advance(event=_RETURN, task_id=dev._TASK_ID)
        with monkeypatch.context() as other:
            other.setenv("CODEX_THREAD_ID", dev._TASK_ID)
            with pytest.raises((TaskConflictError, PermissionError)):
                _advance(event=_RETURN)
        assert [db.execute("PRAGMA data_version").fetchone() for db in stores] == versions
    assert _read_wait(waiting, "manager") == previous
    pilot.assert_called_once()
    for role in roles:
        role.assert_not_called()


def test_dispatch_survives_checkpoint_lock(pilot: Mock, tmp_path: Path) -> None:
    with _lock_workspace("pilot-checkpoints"), pytest.raises(PilotHandoffError) as caught:
        _advance(event=_PLAN)
    assert caught.value.decision == _DISPATCH
    assert _PLAN.text not in str(caught.value) and repr(_DISPATCH) not in repr(caught.value)
    assert _query().phase == "manager"
    assert not (tmp_path / "tasks.graph.sqlite3").exists()
    # 原号重查只补等待点，不二次产生决定。
    assert _advance(event=_PLAN) == _query()
    _read_wait(tmp_path / "tasks.graph.sqlite3", "manager")
    pilot.assert_called_once()
    result = _advance(event=ManagerReturn(_PLAN.text, caught.value.decision, _MANAGER))
    assert result.phase == "approved" and result.decision == _APPROVAL
    assert pilot.call_count == 2


def test_approval_survives_lock_after_review(waiting: Path, pilot: Mock) -> None:
    original = _read_wait(waiting, "manager")
    with ExitStack() as stack:

        def review(text: str, **kwargs: object) -> PilotDecision:
            assert text == _PLAN.text
            stack.enter_context(_lock_workspace("pilot-checkpoints"))
            return _APPROVAL

        pilot.side_effect = review
        with pytest.raises(PilotHandoffError) as caught:
            _advance(event=_RETURN)
    assert caught.value.decision == _APPROVAL and _SUMMARY not in repr(caught.value)
    assert _query().phase == "approved"
    assert _read_wait(waiting, "manager") == original
    with pytest.raises(TaskConflictError):
        _advance(event=_RETURN)
    assert _advance(event=_PLAN) == _query()
    _read_wait(waiting, "approved")
    handoff = _designed_handoff(_MANAGER).model_copy(update={"goal": _SUMMARY})
    event = Development(caught.value.decision, _MANAGER, handoff)
    assert _advance(event=event).phase == "developing"
    assert pilot.call_count == 2


def test_wrong_manager_report_keeps_exact_interrupt(waiting: Path, pilot: Mock) -> None:
    original = _read_wait(waiting, "manager")
    wrong = json.dumps(json.loads(_MANAGER) | {"task_id": dev._TASK_ID})
    with pytest.raises(ValueError):
        _advance(event=ManagerReturn(_PLAN.text, _DISPATCH, wrong))
    assert _read_wait(waiting, "manager") == original
    pilot.assert_called_once()
    assert _advance(event=_RETURN).phase == "approved"


def test_unavailable_tester_keeps_exact_interrupt(
    developing: Development, tmp_path: Path, roles: tuple[Mock, Mock, Mock]
) -> None:
    run = _submit(developing)
    path = tmp_path / "tasks.graph.sqlite3"
    original = _read_wait(path, "preflight")
    with pytest.raises(PermissionError):
        _query(event=Verify(run, _CHECKS, _SCOPE), authorized=True)
    assert _read_wait(path, "preflight") == original
    for role in roles:
        role.assert_not_called()


def test_corrupt_graph_blocks_review_but_not_task_lookup(
    waiting: Path, pilot: Mock, roles: tuple[Mock, Mock, Mock]
) -> None:
    waiting.write_bytes(b"fixture-corrupt-graph")
    with pytest.raises(TaskConflictError):
        _advance(event=_RETURN)
    assert _query().phase == "manager"
    assert waiting.read_bytes() == b"fixture-corrupt-graph"
    pilot.assert_called_once()
    for role in roles:
        role.assert_not_called()


@pytest.mark.parametrize(("field", "wrong"), [("phase", "approved"), ("binding", "0" * 64)])
def test_mismatched_checkpoint_cannot_consume_manager_wait(
    waiting: Path, pilot: Mock, roles: tuple[Mock, Mock, Mock], field: str, wrong: str
) -> None:
    point, writer = _read_wait(waiting, "manager")
    assert point.parent_config and point.checkpoint["channel_values"][field] != wrong
    # 保留原有线程、检查点编号和中断，仅替换可正常反序列化的阶段或归属摘要。
    point.checkpoint["channel_values"][field] = wrong
    with SqliteSaver.from_conn_string(str(waiting)) as saver:
        assert saver.put(point.parent_config, point.checkpoint, point.metadata, {}) == point.config
    with pytest.raises(TaskConflictError):
        _advance(event=_RETURN)
    assert _query().phase == "manager"
    assert _read_wait(waiting, "manager") == (point, writer)
    pilot.assert_called_once()
    for role in roles:
        role.assert_not_called()
