"""模拟本机双向协议，不访问模型、凭据或存档。"""

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from core.development.codex_model import codex_command, evaluation_workspace
from core.development.swe_driver import _Session, run_metered
from core.development.swe_usage import TurnMeter
from core.intent.task_state import MonitoringInterruptedError
from core.logger.codex_events import CodexEvents


def _handshake(root: Path, write: bool = True) -> dict[str, object]:
    return {
        "activePermissionProfile": {"id": ":workspace" if write else ":read-only"},
        "approvalPolicy": "never",
        "model": "gpt-test",
        "reasoningEffort": "low",
        "cwd": str(root),
        "runtimeWorkspaceRoots": [str(root)],
        "thread": {"ephemeral": True, "id": "t"},
        "sandbox": {"type": "workspaceWrite" if write else "readOnly", "networkAccess": False},
    }


def _session(root: Path, write: bool = False) -> _Session:
    cmd = codex_command("codex", write)[1]
    session = _Session([*cmd, "-"], root, b"prompt", CodexEvents(None), TurnMeter())
    session.receive(b'{"id":1,"result":{}}')
    return session


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("sandbox", {"type": "workspaceWrite"}),
        ("sandbox", {"type": "readOnly", "networkAccess": True}),
        ("approvalPolicy", "on-request"),
        ("activePermissionProfile", {"id": ":workspace"}),
        ("model", "other"),
        ("runtimeWorkspaceRoots", []),
        ("thread", {"ephemeral": False, "id": "t"}),
    ],
)
def test_guard_before_turn(field: str, value: object) -> None:
    with evaluation_workspace("gpt-test") as root:
        session = _session(root)
        result = _handshake(root, False)
        result[field] = value
        with pytest.raises(ValueError):
            session.receive(json.dumps(dict(id=2, result=result)).encode())
        assert b"prompt" not in session.pending


@pytest.mark.parametrize(
    "terminal",
    [
        b'{"method":"turn/completed","params":{"threadId":"t",'
        b'"turn":{"id":"ok","status":"failed"}}}',
        b'{"method":"error","params":{"threadId":"t","turnId":"ok","willRetry":false}}',
    ],
)
def test_unknown_usage_and_mismatched_turn(terminal: bytes) -> None:
    with evaluation_workspace("gpt-test") as root:
        session = _session(root)
        session.receive(json.dumps(dict(id=2, result=_handshake(root, False))).encode())
        session.receive(b'{"id":3,"result":{"turn":{"id":"ok"}}}')
        session.receive(b'{"method":"thread/tokenUsage/updated","params":{"threadId":"t"}}')
        assert session.usage == {}
        with pytest.raises(ValueError):
            session.receive(b'{"method":"item/started","params":{"threadId":"t","turnId":"bad"}}')
        with pytest.raises(ValueError, match="改派"):
            session.receive(b'{"method":"model/rerouted","params":{"threadId":"t","toModel":"x"}}')
        session.receive(b'{"method":"error","params":{"threadId":"t","willRetry":true}}')
        assert not session.events.has_failed
        with pytest.raises(RuntimeError):
            session.receive(terminal)
        assert session.events.has_failed and not session.events.has_completed


@pytest.mark.parametrize("fault", ["rollback", "inconsistent", "unfinished"])
def test_incomplete_turn_cannot_publish_totals(fault: str) -> None:
    with evaluation_workspace("gpt-test") as root:
        session = _session(root)
        session.receive(json.dumps(dict(id=2, result=_handshake(root, False))).encode())
        session.receive(b'{"id":3,"result":{"turn":{"id":"ok"}}}')

        def notify(method: str, **values: object) -> None:
            data = dict(threadId="t", turnId="ok", **values)
            session.receive(json.dumps(dict(method=method, params=data)).encode())

        total = dict(inputTokens=50, cachedInputTokens=2, outputTokens=8, totalTokens=58)
        notify("thread/tokenUsage/updated", tokenUsage={"total": total})
        if fault == "unfinished":
            notify("item/started", item={"type": "fileChange", "id": "f"})
        else:
            if fault == "rollback":
                total.update(inputTokens=10, totalTokens=18)
            else:
                total.update(inputTokens=70, totalTokens=99)
            notify("thread/tokenUsage/updated", tokenUsage={"total": total})
        with patch("core.logger.codex_events.log_event") as log:
            notify("turn/completed", turn={"id": "ok", "status": "completed"})
            assert "input_tokens" not in log.call_args.kwargs
        assert session.usage == {} and not session.meter.is_complete


_FAKE_SERVER = """
import json,sys
def send(**data):
 print(json.dumps(data),flush=True)
def receive(name):
 msg=json.loads(sys.stdin.readline())
 assert msg["method"]==name
 return msg.get("params")
receive("initialize")
send(id=1,result={})
receive("initialized")
params=receive("thread/start")
assert params["ephemeral"] and params["permissions"]==":workspace"
send(id=2,result=json.loads(sys.argv[1]))
params=receive("turn/start")
assert params["outputSchema"]=={"type":"object"} and params["input"][0]["text"]=="probe"*20000
send(id=3,result={"turn":{"id":"r"}})
def notify(method, **data):
 send(method=method,params=dict(threadId="t",turnId="r",**data))
notify("turn/started",turn={"id":"r"})
tool=dict(type="commandExecution",id="private",command="rg sensitive")
notify("item/started",item=tool)
notify("item/completed",item=dict(tool,status="completed",exitCode=0,aggregatedOutput="secret"))
for n in (30,70):
 notify("thread/tokenUsage/updated",tokenUsage={"total":{
    "inputTokens":n, "cachedInputTokens":10,"outputTokens":3}})
notify("item/completed",item={"type":"agentMessage","phase":"final_answer","text":"answer"})
notify("turn/completed",turn={"id":"r","status":"completed"})
assert not sys.stdin.read()
"""


@pytest.mark.parametrize("mode", ["success", "broken", "timeout", "oversized"])
def test_protocol_process(tmp_path: Path, mode: str) -> None:
    schema = tmp_path / "schema.json"
    schema.write_text('{"type":"object"}', encoding="utf8")
    path = tmp_path / "response.txt"
    events = CodexEvents(None)
    meter = TurnMeter()
    spawn = subprocess.Popen
    with (
        evaluation_workspace("gpt-test") as root,
        patch("core.logger.codex_events.log_event") as log,
        patch("core.development.swe_driver.subprocess.Popen") as popen,
    ):
        command = codex_command("codex", True)[1]
        command.extend(["--output-last-message", str(path), "--output-schema", str(schema), "-"])
        program = _FAKE_SERVER if mode == "success" else 'print("secret",flush=True)'
        if mode == "oversized":
            program = 'import sys;print("x"*1048577,flush=True);sys.stdin.read()'
        popen.side_effect = lambda args, **kwargs: spawn(
            [sys.executable, "-u", "-c", program, json.dumps(_handshake(root))], **kwargs
        )

        def run() -> None:
            run_metered(
                command,
                prompt=b"probe" * 20000,
                cwd=root,
                env={},
                events=events,
                warning_seconds=10,
                timeout=0 if mode == "timeout" else 10,
                meter=meter,
            )

        if mode == "success":
            run()
            assert events.has_completed and path.read_text(encoding="utf8") == "answer"
            assert [(s.stage, s.input_tokens) for s in meter.samples] == [
                ("search", 30),
                ("final", 40),
            ]
            assert log.call_args.kwargs["input_tokens"] == 70
            assert log.call_args.kwargs["cached_input_tokens"] == 10
            assert "tool.completed" in str(log.call_args_list)
        else:
            with pytest.raises(
                subprocess.TimeoutExpired if mode == "timeout" else MonitoringInterruptedError
            ):
                run()
            assert not path.exists()
        assert "secret" not in str(log.call_args_list) and "sensitive" not in str(
            log.call_args_list
        )
        popen.assert_called_once()
        args = popen.call_args.args[0]
        assert (
            args[1:3] == ["app-server", "--stdio"]
            and "multi_agent" in args
            and "mcp_servers={}" in args
        )
