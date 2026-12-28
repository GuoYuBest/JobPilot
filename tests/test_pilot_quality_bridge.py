"""可信桌面宿主交接协议的隔离测试。"""

import json
from io import StringIO
from types import SimpleNamespace
from typing import Any

import pytest

from workbench.workflow import pilot_quality_bridge as bridge
from workbench.workflow.pilot_developer import PilotDeveloperRun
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
