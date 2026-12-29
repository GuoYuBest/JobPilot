"""可信桌面宿主交接协议的隔离测试。"""

import json
import sys
from collections.abc import Callable
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_pilot_developer import _ready_test_worktree, _test_report
from test_pilot_developer import developer_project as developer_project

from workbench.agents.pilot_tester import PilotTestResult
from workbench.tools.check_tools import DEFAULT_PYTHON_CHECK_TIMEOUT_SECONDS
from workbench.workflow import entry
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
