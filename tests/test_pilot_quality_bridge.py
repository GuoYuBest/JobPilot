"""可信桌面宿主交接协议的隔离测试。"""

import json
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from contextlib import nullcontext, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_pilot_developer import _ready_test_worktree, _test_report
from test_pilot_developer import developer_project as developer_project
from test_pilot_native_run import _bind, _start

from workbench.agents.pilot_tester import PilotTestResult
from workbench.tools.check_tools import DEFAULT_PYTHON_CHECK_TIMEOUT_SECONDS
from workbench.workflow import entry
from workbench.workflow import pilot_native_run as native_run
from workbench.workflow import pilot_quality_bridge as bridge
from workbench.workflow import pilot_test_checks as checks
from workbench.workflow.pilot_developer import PilotDeveloperRun
from workbench.workflow.pilot_native_run import PilotNativeRunError
from workbench.workflow.pilot_quality import PilotDefect
from workbench.workflow.pilot_tester import PilotTesterRun, PilotTesterSnapshot

_DEV = PilotDeveloperRun(task_id="a" * 32, call_id="b" * 32)
_TEST = PilotTesterRun(
    task_id=_DEV.task_id,
    call_id="c" * 32,
    developer_call_id=_DEV.call_id,
    candidate_tree="d" * 40,
    check_ids=("fixed",),
)
_INITIAL = {
    "developer_run": _DEV.model_dump(),
    "checks": [{"check_id": "fixed", "operation": "frontend_tests", "targets": []}],
    "authorized": True,
    "tester_available": True,
    "developer_available": True,
}


def _input(*messages: dict[str, Any]) -> StringIO:
    return StringIO("".join(json.dumps(message) + "\n" for message in messages))


def test_stdio_bridge_drives_real_host_callbacks_without_echoing_role_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = "raw receipt stays inside the bridge"
    stdin = _input(
        _INITIAL,
        {"event": "started", "call_id": _TEST.call_id, "origin_verified": True},
        {
            "event": "returned",
            "call_id": _TEST.call_id,
            "origin_verified": True,
            "execution_stopped": True,
            "report": payload,
        },
    )
    stdout = StringIO()
    marked: list[bool] = []

    def run_quality(**kwargs: Any) -> SimpleNamespace:
        assert kwargs["developer_run"] == _DEV
        assert kwargs["checks"][0].check_id == "fixed"
        assert (
            kwargs["run_tester"](_TEST, "verified-mailbox", lambda: marked.append(True)) == payload
        )
        return SimpleNamespace(status="passed_waiting_review", developer_run=_DEV, test_run=_TEST)

    monkeypatch.setattr(bridge, "run_pilot_quality_loop", run_quality)
    bridge.serve_pilot_quality(stdin, stdout)
    events = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert [event["event"] for event in events] == ["launch_tester", "started_ack", "finished"]
    assert events[0]["mailbox"] == "verified-mailbox"
    assert marked == [True]
    assert payload not in stdout.getvalue()


@pytest.mark.parametrize(
    "receipt",
    [
        {"event": "started", "call_id": "e" * 32, "origin_verified": True},
        {"event": "started", "call_id": _TEST.call_id, "origin_verified": False},
    ],
)
def test_stdio_bridge_never_acts_on_unbound_or_unknown_start(receipt: dict[str, Any]) -> None:
    stdout = StringIO()
    host = bridge._Host(_input(receipt), stdout)
    with pytest.raises(bridge.PilotQualityProtocolError):
        host.test(_TEST, "unused-mailbox", lambda: pytest.fail("不得激活未核实的独测"))
    assert [json.loads(line)["event"] for line in stdout.getvalue().splitlines()] == [
        "launch_tester"
    ]


def test_stdio_bridge_rejects_finish_with_active_role() -> None:
    stdout = StringIO()
    host = bridge._Host(
        _input(
            {"event": "started", "call_id": _TEST.call_id, "origin_verified": True},
            {
                "event": "returned",
                "call_id": _TEST.call_id,
                "origin_verified": True,
                "execution_stopped": False,
                "report": "still running",
            },
        ),
        stdout,
    )
    marked: list[bool] = []
    with pytest.raises(bridge.PilotQualityProtocolError, match="退出"):
        host.test(_TEST, "verified-mailbox", lambda: marked.append(True))
    assert marked == [True]
    assert "still running" not in stdout.getvalue()


def test_stdio_bridge_passes_diagnosis_and_repair_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    defect = {"check_id": "fixed", "path": "frontend/app.ts", "summary": "实际类型检查失败"}
    repaired = _DEV.model_copy(update={"call_id": "e" * 32})
    stdout = StringIO()
    host = bridge._Host(
        _input(
            {"event": "diagnosis", "call_id": _TEST.call_id, "defect": defect},
            {"event": "started", "call_id": repaired.call_id, "origin_verified": True},
            {
                "event": "returned",
                "call_id": repaired.call_id,
                "origin_verified": True,
                "execution_stopped": True,
                "report": "developer report",
            },
        ),
        stdout,
    )
    snapshot = PilotTesterSnapshot(run=_TEST, state="failed", results=None)
    verified = host.diagnose(snapshot)
    assert verified == PilotDefect(**defect)
    assert verified is not None
    monkeypatch.setattr(bridge, "pilot_quality_repair_paths", lambda run: ("frontend/app.ts",))
    assert host.repair(repaired, verified, lambda: None) == "developer report"
    diagnosis, launch, ack = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert diagnosis["attempt"]["run"]["call_id"] == _TEST.call_id
    assert launch["defect"] == defect and launch["allowed_paths"] == ["frontend/app.ts"]
    assert ack["call_id"] == repaired.call_id


@pytest.mark.parametrize("line", ["", "{}"])
def test_stdio_bridge_rejects_partial_messages(line: str) -> None:
    with pytest.raises(bridge.PilotQualityProtocolError, match="中断"):
        bridge._Host(StringIO(line), StringIO()).read_line()


@pytest.mark.parametrize("scenario", ["passed", "missing_evidence", "unknown"])
def test_native_tester_cli_signs_only_host_evidence_and_never_relaunches(
    developer_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    scenario: str,
) -> None:
    (developer_project / ".git/info/exclude").write_text("/output/tests/*\n", encoding="utf-8")
    developer = _ready_test_worktree(developer_project)
    target = "tests/test_example.py"
    initial = {
        **_INITIAL,
        "developer_run": developer.model_dump(),
        "checks": [{"check_id": "python", "operation": "pytest", "targets": [target]}],
    }
    calls: list[PilotTesterRun] = []
    executions: list[list[str]] = []
    passed = PilotTestResult(check_id="python", outcome="passed")

    def fixed_check(root: Path, targets: list[str]) -> str:
        assert root == developer_project
        executions.append(targets)
        return f"{target}: 1 passed"

    def run_native(
        task_id: str,
        *,
        stage: str,
        message: str,
        authorized: bool,
        on_started: Callable[[], None],
        run: PilotTesterRun,
    ) -> str:
        assert task_id == run.task_id == developer.task_id
        assert run.developer_call_id == developer.call_id
        assert run.check_ids == ("python",)
        assert stage == "tester" and authorized is True
        (mailbox,) = (developer_project / "output/tests").glob("pilot-sandbox-*")
        assert mailbox.name in message
        calls.append(run)
        on_started()
        if scenario == "unknown":
            raise PilotNativeRunError("opaque native failure")
        if scenario == "passed":
            output = StringIO()
            with redirect_stdout(output):
                assert checks.main((mailbox.name, "python")) == 0
            assert output.getvalue() == "passed\n"
        return _test_report(run, results=[passed.model_dump()])

    monkeypatch.setitem(checks._PYTHON, "pytest", fixed_check)
    monkeypatch.setattr(bridge, "run_pilot_native_role", run_native)
    monkeypatch.setattr(sys, "stdin", _input(initial))
    exit_code = bridge.main(["--native-tester"])
    capture = capsys.readouterr()
    (run,) = calls
    assert "launch_tester" not in capture.out and "opaque native failure" not in capture.err
    snapshot = entry.find_pilot_tester_run(task_id=developer.task_id)
    assert snapshot is not None and snapshot.run == run
    if scenario == "passed":
        assert exit_code == 0
        assert json.loads(capture.out)["status"] == "passed_waiting_review"
        assert snapshot.state == "passed" and snapshot.results == (
            passed.model_copy(update={"timeout_seconds": DEFAULT_PYTHON_CHECK_TIMEOUT_SECONDS}),
        )
        assert executions == [[target]]
    else:
        assert snapshot.state == "started" and snapshot.results is None
        assert executions == []
        if scenario == "unknown":
            assert exit_code == 0
            assert json.loads(capture.out)["status"] == "unknown"
        else:
            assert exit_code == 1 and capture.out == ""
            assert "请按原任务查询当前状态" in capture.err

    recheck = StringIO()
    bridge.serve_pilot_quality(_input(initial), recheck, native_tester=True)
    repeated = json.loads(recheck.getvalue())
    assert repeated["test_run"] == run.model_dump(mode="json")
    assert repeated["status"] == ("passed_waiting_review" if scenario == "passed" else "unknown")
    assert calls == [run]


@pytest.mark.parametrize(
    ("fault", "category"),
    [("malformed", "communication"), ("pipe", "communication"), ("activate", "storage")],
)
def test_native_tester_preserves_protocol_and_activation_errors(
    developer_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fault: str,
    category: str,
) -> None:
    (developer_project / ".git/info/exclude").write_text("/output/tests/*\n", encoding="utf-8")
    developer = _ready_test_worktree(developer_project)
    request = _INITIAL | {"developer_run": developer.model_dump()}
    secret = "dummy-sensitive-protocol-data"
    launches = 0

    def fail_storage(*args: object) -> None:
        raise sqlite3.OperationalError(secret)

    def exchange(child: object, session: native_run._Session, timeout: float) -> None:
        nonlocal launches
        launches += 1
        bound = _start(session.on_started)
        _bind(bound)
        if fault == "pipe":
            raise BrokenPipeError(secret)
        if fault == "malformed":
            bound.receive(secret.encode())
        assert bound.error is not None
        raise bound.error

    if fault == "activate":
        monkeypatch.setattr(checks, "_save_check_result", fail_storage)
    # 只替换原生进程，保留宿主核验候选使用的 Git。
    monkeypatch.setattr(native_run, "resolve_codex_cli", lambda _: "fake-codex")
    monkeypatch.setattr(native_run, "_pilot_mcp_overrides", lambda *args: [])
    monkeypatch.setattr(native_run, "build_child_environment", dict)
    monkeypatch.setattr(
        native_run,
        "subprocess",
        SimpleNamespace(
            PIPE=subprocess.PIPE,
            DEVNULL=subprocess.DEVNULL,
            SubprocessError=subprocess.SubprocessError,
            Popen=lambda *args, **kw: nullcontext(SimpleNamespace(poll=lambda: 0)),
        ),
    )
    monkeypatch.setattr(native_run, "_exchange", exchange)
    for _ in range(2):
        output = StringIO()
        bridge.serve_pilot_quality(_input(request), output, native_tester=True)
        pending = json.loads(output.getvalue())
        assert pending["status"] == "unknown" and "test_results" not in pending
        snapshot = entry.find_pilot_tester_run(task_id=developer.task_id)
        assert snapshot and snapshot.state == "started" and snapshot.results is None
        assert pending["test_run"] == snapshot.run.model_dump(mode="json")
        assert secret not in output.getvalue()
    log = (tmp_path / "llm.jsonl").read_text("utf-8")
    captured = capsys.readouterr()
    assert launches == 1 and secret not in log + captured.out + captured.err
    failures = [json.loads(line)["event"] for line in log.splitlines() if ".unconfirmed" in line]
    assert failures == [f"pilot.tester.{category}.unconfirmed"]


@pytest.mark.parametrize(
    ("fault", "event"),
    [
        ("disconnect", "communication"),
        ("storage", "storage"),
        ("invalid_report", "report"),
        ("wrong_call", "receipt"),
        ("lost_exit", "execution"),
    ],
)
def test_recover_after_check_without_publishing_unsigned_results(
    developer_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fault: str,
    event: str,
) -> None:
    (developer_project / ".git/info/exclude").write_text("/output/tests/*\n", encoding="utf-8")
    developer = _ready_test_worktree(developer_project)
    request = _INITIAL | {
        "developer_run": developer.model_dump(),
        "checks": [
            {"check_id": name, "operation": "pytest", "targets": ["tests/test_example.py"]}
            for name in ("first", "last")
        ],
    }
    calls: list[PilotTesterRun] = []
    executed: list[str] = []
    secret = "dummy-sensitive-tool-output"

    def check(root: Path, plan: checks.PilotApprovedCheck) -> PilotTestResult:
        assert root == developer_project
        executed.append(plan.check_id)
        return PilotTestResult(
            check_id=plan.check_id,
            outcome="passed",
            timeout_seconds=DEFAULT_PYTHON_CHECK_TIMEOUT_SECONDS,
        )

    def native(
        task_id: str, *, on_started: Callable[[], None], run: PilotTesterRun, **_: object
    ) -> str:
        assert task_id == developer.task_id
        calls.append(run)
        on_started()
        (box,) = (developer_project / "output/tests").glob("pilot-sandbox-*")
        results = []
        for key in run.check_ids:
            echo = StringIO()
            with redirect_stdout(echo):
                assert checks.main((box.name, key)) == 0
            assert echo.getvalue() == "passed\n"
            results.append({"check_id": key, "outcome": "passed"})
            if len(calls) == 1:
                if fault == "lost_exit":
                    raise PilotNativeRunError(secret)
                if fault == "storage":
                    raise sqlite3.OperationalError(secret)
                if fault == "disconnect":
                    raise BrokenPipeError(secret)
                if fault == "wrong_call":
                    return _test_report(run, call_id="e" * 32, results=results)
                return secret
        return _test_report(run, results=results)

    monkeypatch.setattr(checks, "_execute_check", check)
    monkeypatch.setattr(bridge, "run_pilot_native_role", native)
    monkeypatch.setattr(sys, "stdin", _input(request))
    assert bridge.main(["--native-tester"]) == (0 if fault == "lost_exit" else 1)
    captured = capsys.readouterr()
    log = (tmp_path / "llm.jsonl").read_text("utf-8")
    assert secret not in captured.out + captured.err + log
    assert f"pilot.tester.{event}.unconfirmed" in log
    assert log.count("pilot.tester.check.passed") == 1
    (old,) = calls
    snapshot = entry.find_pilot_tester_run(task_id=developer.task_id)
    assert snapshot and snapshot.state == "started" and snapshot.results is None
    output = StringIO()
    bridge.serve_pilot_quality(_input(request), output, native_tester=True)
    pending = json.loads(output.getvalue())
    assert pending["status"] == "unknown" and "test_results" not in pending
    assert [item["check_id"] for item in pending["check_progress"]] == ["first"]
    assert calls == [old] and executed == ["first"]
    retry = dict(
        blocked_call_id=old.call_id,
        execution_stopped=True,
        recovery_verified=True,
        recover_interrupted=True,
    )
    output = StringIO()
    bridge.serve_pilot_quality(_input(request | {"test_retry": retry}), output, native_tester=True)
    assert json.loads(output.getvalue())["status"] == "passed_waiting_review"
    assert executed == ["first", "last"]
    assert len(calls) == 2 and calls[-1].call_id != old.call_id
