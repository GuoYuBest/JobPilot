"""F05-01 至 04。隔离直连验收图，逐项对照正式签收、进度和展示。"""

import json
import socket
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import Mock, call

import pytest
import test_pilot_developer as dev
import test_pilot_lifecycle as lifecycle
from test_pilot_developer import developer_project as developer_project
from test_pilot_graph import roles as roles
from test_pilot_lifecycle import approved as approved
from test_pilot_lifecycle import developing as developing
from test_pilot_lifecycle import pilot as pilot
from test_pilot_workflow import _SCOPE, _TARGET

from workbench.agents.pilot_tester import PilotTestResult
from workbench.tools.tool_scope import ToolError
from workbench.workflow import entry
from workbench.workflow import pilot_quality_bridge as bridge
from workbench.workflow import pilot_test_checks as mailbox
from workbench.workflow.pilot_acceptance import acceptance_evidence
from workbench.workflow.pilot_codex import return_codex_candidate
from workbench.workflow.pilot_developer import PilotDeveloperRun
from workbench.workflow.pilot_lifecycle import Development, LifecycleResult, Repair, Verify
from workbench.workflow.pilot_native_run import PilotNativeRunError
from workbench.workflow.pilot_quality import PilotQualityResult
from workbench.workflow.pilot_tester import PilotTesterRun, PilotTestRetry, read_pilot_test_retry
from workbench.workflow.task_store import TaskConflictError, lock_task_store, read_task_store

_FIRST = lifecycle._CHECKS[0]
_SECOND = lifecycle._behavior_check(_TARGET + "::test_second", check_id="second")
pytestmark = pytest.mark.parametrize("approved", [(_FIRST, _SECOND)], indirect=True)
_FAILED = PilotTestResult(check_id="fixed", outcome="failed", timeout_seconds=90)
_PASSED = PilotTestResult(check_id="second", outcome="passed", timeout_seconds=90)
_TIMEOUT = PilotTestResult(
    check_id="second", outcome="unverified", reason="timeout", timeout_seconds=90
)


@pytest.fixture(autouse=True)
def isolated_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """任务库、图检查点和锁只许在本用例临时目录中打开。"""
    connect = sqlite3.connect
    attempts: list[str] = []

    def local(database: str | Path, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        if str(database) != (tmp_path / "tasks.sqlite3").as_uri() + "?mode=ro" and (
            Path(database).resolve().parent != tmp_path.resolve()
        ):
            attempts.append("非隔离数据库")
            raise AssertionError(attempts[-1])
        connection: sqlite3.Connection = connect(database, *args, **kwargs)
        return connection

    def deny(*args: object, **kwargs: object) -> None:
        attempts.append("外发连接")
        raise AssertionError(attempts[-1])

    monkeypatch.setattr(sqlite3, "connect", local)
    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)
    yield
    assert not attempts


def _reply(root: Path, status: str | None, keys: tuple[str, ...]) -> Callable[..., str]:
    """只模拟角色。结果由宿主信箱产生，None 表示未收到正式回执。"""

    def respond(
        task_id: str, *, run: PilotTesterRun, on_started: Callable[[], None], **_: object
    ) -> str:
        assert task_id == run.task_id == lifecycle._TASK
        (box,) = (root / "output/tests").glob("pilot-sandbox-*")
        on_started()
        results = []
        for key in keys:
            with redirect_stdout(StringIO()) as output:
                assert mailbox.main((box.name, key)) == 0
            results.append({"check_id": key, "outcome": output.getvalue().strip()})
        if status is None:
            raise PilotNativeRunError("原生测试回执未确认")
        return dev._test_report(run, status=status, results=results)

    return respond


def _check_evidence(
    saved: LifecycleResult,
    quality: PilotQualityResult,
    *,
    state: str,
    results: tuple[PilotTestResult, ...] | None,
    progress: tuple[PilotTestResult, ...],
    checks: tuple[str, str],
) -> None:
    current = saved.state
    assert current and current.test and current.review is None and current.repair_round == 0
    test = current.test
    run = test.run
    assert (test.state, test.results, current.progress) == (state, results, progress)
    assert (quality.test_run, quality.test_results) == (run, results)
    assert entry.find_pilot_tester_run(task_id=run.task_id) == test
    assert lifecycle._query().state == current
    expected = {
        "A1": {
            "checks": {"fixed": checks[0], "second": checks[1]},
            "review_passed": False,
            "scenarios": {
                key: {"kind": kind, "check_id": "fixed", "outcome": checks[0]}
                for key, kind in (("H1", "normal"), ("H2", "boundary"), ("T1", "failure"))
            },
        }
    }
    with read_task_store() as db:
        assert db is not None
        rows = db.execute(
            "SELECT t.call_id,t.state,t.results,p.results FROM pilot_tester_runs t "
            "JOIN pilot_test_progress p ON p.call_id=t.call_id WHERE t.task_id=?",
            (run.task_id,),
        ).fetchall()
        assert len(rows) == 1
        call_id, stage, signed, raw = rows[0]
        assert (call_id, stage) == (run.call_id, state)
        if results is None:
            assert signed is None
        else:
            assert json.loads(signed) == [item.model_dump() for item in results]
        assert json.loads(raw) == [item.model_dump() for item in progress]
        assert db.execute(
            "SELECT count(*) FROM pilot_codex_candidates WHERE task_id=? AND returned IS NOT NULL",
            (run.task_id,),
        ).fetchone() == (0,)
        assert acceptance_evidence(db, run) == expected
    display: dict[str, object] = {"acceptance": expected}
    if results is not None and state == "blocked":
        display["test_results"] = [item.model_dump(exclude_none=True) for item in results]
    if quality.status == "unknown" and progress:
        display["check_progress"] = [item.model_dump(exclude_none=True) for item in progress]
    assert bridge._test_evidence(quality) == display


def _assert_repair_denied(candidate: PilotDeveloperRun) -> None:
    with pytest.raises(TaskConflictError, match="当前阶段不允许该事件"):
        lifecycle._advance(event=Repair(candidate, True))
    with pytest.raises(TaskConflictError, match="不能把未知、受阻或缺少定位的结果当作返修"):
        return_codex_candidate(run=candidate, authorized=True, execution_stopped=True)


@pytest.mark.parametrize(
    ("status", "second", "refused"),
    [
        pytest.param("failed", _PASSED, False, id="F05-01"),
        pytest.param("blocked", _PASSED, True, id="F05-02"),
        pytest.param("blocked", _TIMEOUT, False, id="F05-03"),
    ],
)
def test_recovery_of_confirmed_failure(
    developer_project: Path,
    developing: Development,
    roles: tuple[Mock, Mock, Mock],
    pilot: Mock,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    second: PilotTestResult,
    refused: bool,
) -> None:
    candidate = lifecycle._submit(developing)
    probe, tester, reviewer = roles
    check = Mock(
        side_effect=[
            ToolError("check_failed", "1 failed", 1),
            ToolError("timeout") if second == _TIMEOUT else f"{_SECOND.targets[0]}: 1 passed",
        ]
    )
    monkeypatch.setitem(mailbox._PYTHON, "pytest", check)
    tester.side_effect = _reply(developer_project, None, ("fixed",))
    verify = Verify(candidate, (_FIRST, _SECOND), _SCOPE)
    original = lifecycle._advance(event=verify)
    assert original.state and original.state.test and original.verification
    assert original.verification.quality.status == "unknown" and not original.failed_checks
    _check_evidence(
        original,
        original.verification.quality,
        state="started",
        results=None,
        progress=(_FAILED,),
        checks=("unverified", "unverified"),
    )
    previous = original.state.test.run
    retry = PilotTestRetry(
        blocked_call_id=previous.call_id,
        execution_stopped=True,
        recovery_verified=True,
        recover_interrupted=True,
    )
    tester.side_effect = _reply(developer_project, status, ("fixed", "second"))
    recover = replace(verify, test_retry=retry)
    if refused:
        with pytest.raises(ValueError, match="中断恢复不能覆盖已确认失败"):
            lifecycle._advance(event=recover)
        saved = lifecycle._advance(event=verify)
        assert saved.state and saved.state.test and saved.verification
        quality = saved.verification.quality
        assert quality.status == "unknown"
        assert saved.phase == "tester" and saved.state.recovery == "verify_original_call"
        assert not saved.failed_checks
    else:
        saved = lifecycle._advance(event=recover)
        assert saved.verification and saved.state
        quality = saved.verification.quality
        assert quality.status == status and saved.failed_checks == ("fixed",)
        assert (saved.phase, saved.state.reason, saved.state.recovery) == (
            ("repair", "test_failed", "verify_defect")
            if status == "failed"
            else ("tester", "mixed.timeout", "manual_check")
        )
    assert saved.state and saved.state.test
    current = saved.state.test.run
    assert current.call_id != previous.call_id and saved.state.retry_of == previous.call_id
    assert current.model_copy(update={"call_id": previous.call_id}) == previous
    archived = read_pilot_test_retry(current)
    assert archived and archived[0] == original.state.test.model_copy(
        update={"results": (_FAILED,)}
    )
    with read_task_store() as db:
        assert db is not None
        assert db.execute(
            "SELECT retry_call_id FROM pilot_test_retries WHERE task_id=?", (current.task_id,)
        ).fetchall() == [(current.call_id,)]
        assert set(
            db.execute(
                "SELECT call_id FROM pilot_test_progress WHERE task_id=?", (current.task_id,)
            )
        ) == {(previous.call_id,), (current.call_id,)}
    if status == "blocked":
        _assert_repair_denied(candidate)
    _check_evidence(
        saved,
        quality,
        state="started" if refused else status,
        results=None if refused else (_FAILED, second),
        progress=(_FAILED, second),
        checks=("unverified", "unverified") if refused else ("failed", second.outcome),
    )
    assert check.call_args_list == [
        call(developer_project, list(item.targets)) for item in (_FIRST, _SECOND)
    ]
    assert probe.call_count == tester.call_count == pilot.call_count == 2
    reviewer.assert_not_called()


@pytest.mark.parametrize("with_progress", [True, False], ids=["F05-04-progress", "F05-04-none"])
def test_missing_formal_result(
    developer_project: Path,
    developing: Development,
    roles: tuple[Mock, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    pilot: Mock,
    with_progress: bool,
) -> None:
    candidate = lifecycle._submit(developing)
    probe, tester, reviewer = roles
    check = Mock(side_effect=ToolError("check_failed", "1 failed", 1))
    monkeypatch.setitem(mailbox._PYTHON, "pytest", check)
    tester.side_effect = _reply(developer_project, None, ("fixed",) if with_progress else ())
    pending = lifecycle._advance(event=Verify(candidate, (_FIRST, _SECOND), _SCOPE))
    assert pending.state and pending.state.test and pending.verification
    assert pending.verification.quality.status == "unknown"
    run = pending.state.test.run
    progress = (_FAILED,) if with_progress else ()
    report = dev._test_report(
        run,
        status="blocked",
        results=[item.model_dump(include={"check_id", "outcome"}) for item in progress],
    )
    incomplete = json.loads(report)
    del incomplete["results"]
    for raw, evidence, error in (
        (None, progress, "缺少原生测试回执"),
        (json.dumps(incomplete), progress, "回执格式无效"),
        (report, None, "须核实本次原生调用的逐项实际检查结果"),
    ):
        with pytest.raises(ValueError, match=error):
            entry.record_pilot_tester_stage(
                run=run,
                status="blocked",
                execution_stopped=True,
                report_origin_verified=True,
                report=raw,
                verified_results=evidence,
            )
        _check_evidence(
            pending,
            pending.verification.quality,
            state="started",
            results=None,
            progress=progress,
            checks=("unverified", "unverified"),
        )

    # 隔离注入旧材料。原始状态可见，正式结果仍为空，失败进度不能升格。
    with lock_task_store() as db, db:
        db.execute("UPDATE pilot_tester_runs SET state='blocked' WHERE call_id=?", (run.call_id,))
    saved = lifecycle._advance(event=Verify(candidate, (_FIRST, _SECOND), _SCOPE))
    assert saved.verification and saved.verification.quality.status == "blocked"
    assert saved.state and saved.phase == "tester" and saved.state.reason == "evidence"
    assert saved.state.recovery == "manual_check" and not saved.failed_checks
    _check_evidence(
        saved,
        saved.verification.quality,
        state="blocked",
        results=None,
        progress=progress,
        checks=("unverified", "unverified"),
    )
    _assert_repair_denied(candidate)
    assert lifecycle._query().state == saved.state
    assert check.call_count == int(with_progress) and pilot.call_count == 2
    probe.assert_called_once()
    tester.assert_called_once()
    reviewer.assert_not_called()


def test_explicit_empty_mailbox_result(
    developer_project: Path,
    developing: Development,
    roles: tuple[Mock, Mock, Mock],
) -> None:
    """F05-04 对照。已激活信箱明确核实空数组，单列为缺证的技术受阻。"""
    candidate = lifecycle._submit(developing)
    probe, tester, reviewer = roles
    tester.side_effect = _reply(developer_project, "blocked", ())
    saved = lifecycle._advance(event=Verify(candidate, (_FIRST, _SECOND), _SCOPE))
    assert saved.state and saved.verification and saved.verification.quality.status == "blocked"
    assert saved.phase == "tester" and saved.state.reason == "evidence"
    assert saved.state.recovery == "manual_check" and not saved.failed_checks
    _check_evidence(
        saved,
        saved.verification.quality,
        state="blocked",
        results=(),
        progress=(),
        checks=("unverified", "unverified"),
    )
    probe.assert_called_once()
    tester.assert_called_once()
    reviewer.assert_not_called()
