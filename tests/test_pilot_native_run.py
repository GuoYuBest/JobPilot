"""真实 App Server 消息结构的离线协议回归。"""

import json
import subprocess
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from workbench.workflow import pilot_native_run as native
from workbench.workflow.pilot_developer import PilotDeveloperRun
from workbench.workflow.pilot_tester import PilotTesterRun


def _send(session: native._Session, **event: Any) -> None:
    session.receive(json.dumps(event).encode())


def _reply(session: native._Session, rpc_id: int, **result: Any) -> None:
    _send(session, id=rpc_id, result=result)


def _notice(session: native._Session, method: str, **params: Any) -> None:
    _send(session, method=method, params=params)


def _start(callback: Callable[[], None] = lambda: None) -> native._Session:
    s = native._Session("tester", ":workspace", "approved message", callback)
    _reply(s, 1)
    _reply(s, 2, config={})
    _reply(
        s,
        3,
        thread={"id": "root", "ephemeral": True},
        cwd=str(native._ROOT),
        runtimeWorkspaceRoots=[str(native._ROOT)],
        approvalPolicy="never",
        activePermissionProfile={"id": ":workspace"},
        sandbox={"type": "workspaceWrite"},
    )
    _notice(s, "turn/started", threadId="root", turn={"id": "root-turn"})
    _reply(s, 4, turn={"id": "root-turn"})
    _notice(
        s, "turn/started", threadId="child", turn={"id": "child-turn", "rootTurnId": "root-turn"}
    )
    assert s.error is None
    return s


def _bind(s: native._Session, *, role: str = "pilot_tester", parent: str = "root") -> None:
    _reply(
        s,
        5,
        thread={
            "id": "child",
            "parentThreadId": parent,
            "agentRole": role,
            "source": {
                "subAgent": {
                    "thread_spawn": {"parent_thread_id": "root", "agent_role": "pilot_tester"}
                }
            },
        },
    )


def _usage(
    s: native._Session, input_tokens: int, cached: int, output: int, *, root: bool = False
) -> None:
    _notice(
        s,
        "thread/tokenUsage/updated",
        threadId="root" if root else "child",
        turnId="root-turn" if root else "child-turn",
        tokenUsage={
            "total": {
                "inputTokens": input_tokens,
                "cachedInputTokens": cached,
                "outputTokens": output,
                "totalTokens": input_tokens + output,
            },
            "last": {"inputTokens": 9999},
        },
    )


def _item(s: native._Session, method: str, *, root: bool = False, **item: Any) -> None:
    _notice(
        s,
        method,
        threadId="root" if root else "child",
        turnId="root-turn" if root else "child-turn",
        item=item,
    )


def _finish(s: native._Session) -> None:
    _notice(s, "turn/completed", threadId="child", turn={"id": "child-turn", "status": "completed"})
    _notice(s, "turn/completed", threadId="root", turn={"id": "root-turn", "status": "completed"})
    assert s.error is None


def test_live_child_binding_ignores_root_usage_and_deduplicates_totals_and_tools() -> None:
    called = []
    s = _start(lambda: called.append(True))
    _usage(s, 100, 100, 25, root=True)
    _item(
        s,
        "item/completed",
        root=True,
        id="coordinator",
        type="subAgentActivity",
        kind="started",
        agentThreadId="child",
    )
    _usage(s, 10, 0, 1)
    _item(s, "item/started", id="tool-1", type="commandExecution", command="raw command")
    assert called == []
    assert s.turn is not None and s.turn.tools == {"tool-1": "commandExecution"}
    assert b'"includeTurns": false' in s.outgoing
    _bind(s)
    assert called == [True]
    for _ in range(2):
        _item(
            s,
            "item/completed",
            id="tool-1",
            type="commandExecution",
            exitCode=1,
            aggregatedOutput="raw output",
        )
        _usage(s, 25, 10, 5)
    _item(
        s,
        "item/completed",
        root=True,
        id="root-final",
        type="agentMessage",
        phase="final_answer",
        text="coordinator report",
    )
    _item(
        s,
        "item/completed",
        id="child-final",
        type="agentMessage",
        phase="final_answer",
        text='{"status":"passed"}',
    )
    _finish(s)
    assert s.report() == '{"status":"passed"}'
    data = s.turn.metrics(clean_finish=True)
    elapsed = data.pop("elapsed_ms")
    assert isinstance(elapsed, int) and elapsed >= 0
    assert data == {
        "input_tokens": 25,
        "cached_input_tokens": 10,
        "output_tokens": 5,
        "tool_count": 1,
        "failed_tool_count": 1,
        "native_complete": True,
    }


@pytest.mark.parametrize("mode", ["unknown", "conflict", "kind conflict"])
@pytest.mark.parametrize("has_known_failure", [False, True])
def test_ambiguous_tool_outcome_keeps_only_verified_measurements(
    mode: str, has_known_failure: bool
) -> None:
    s = _start()
    _bind(s)
    _usage(s, 10, 3, 2)
    _item(s, "item/started", id="ambiguous", type="commandExecution")
    if mode == "unknown":
        _item(s, "item/completed", id="ambiguous", type="commandExecution")
    else:
        _item(s, "item/completed", id="ambiguous", type="commandExecution", exitCode=1)
        if mode == "conflict":
            _item(s, "item/completed", id="ambiguous", type="commandExecution", exitCode=0)
        else:
            _item(s, "item/completed", id="ambiguous", type="fileChange", status="completed")
    if has_known_failure:
        _item(s, "item/completed", id="failed", type="commandExecution", exitCode=1)
    _finish(s)
    assert s.turn is not None
    metrics = s.turn.metrics(clean_finish=True)
    assert metrics["input_tokens"] == 10
    assert isinstance(metrics["elapsed_ms"], int)
    assert metrics["tool_count"] == (2 if has_known_failure else 1)
    assert metrics.get("failed_tool_count") == (1 if has_known_failure else None)
    assert metrics["native_complete"] is False


@pytest.mark.parametrize("invalid", ["role", "parent", "extra", "turn", "approval", "root tool"])
def test_invalid_native_binding_stops_without_substituting_root_report(invalid: str) -> None:
    called = []
    s = _start(lambda: called.append(True))
    if invalid == "role":
        _bind(s, role="pilot_developer")
    elif invalid == "parent":
        _bind(s, parent="other-root")
    elif invalid == "extra":
        _notice(s, "turn/started", threadId="unrelated", turn={"id": "other-turn"})
    elif invalid == "turn":
        _notice(s, "thread/tokenUsage/updated", threadId="child", turnId="other-turn")
    elif invalid == "approval":
        _send(s, id=100, method="item/commandExecution/requestApproval")
    else:
        _item(s, "item/started", root=True, id="bad", type="commandExecution")
    _bind(s)
    assert isinstance(s.error, native.PilotNativeRunError)
    assert called == []
    with pytest.raises(native.PilotNativeRunError):
        s.report()


@pytest.mark.parametrize("has_usage", [False, True])
def test_zero_requires_observation_and_receipt_requires_actual_child(has_usage: bool) -> None:
    s = _start()
    _bind(s)
    if has_usage:
        _usage(s, 0, 0, 0)
    _item(
        s,
        "item/completed",
        root=True,
        id="root-final",
        type="agentMessage",
        phase="final_answer",
        text="coordinator report",
    )
    _finish(s)
    assert s.turn is not None
    metrics = s.turn.metrics(clean_finish=True)
    assert ("input_tokens" in metrics) is has_usage
    assert metrics.get("input_tokens") == (0 if has_usage else None)
    assert metrics["tool_count"] == 0
    assert metrics["native_complete"] is has_usage
    with pytest.raises(native.PilotNativeRunError, match="实际最终回执"):
        s.report()


@pytest.mark.parametrize("foreign", [False, True])
def test_receipt_fallback_reads_wait_state_only_for_the_bound_child(foreign: bool) -> None:
    s = _start()
    _bind(s)
    states = {"child": {"status": "completed", "message": "actual child receipt"}}
    if foreign:
        states["other"] = {"status": "completed", "message": "foreign receipt"}
    _item(
        s,
        "item/completed",
        root=True,
        id="wait",
        type="collabAgentToolCall",
        status="completed",
        tool="wait",
        senderThreadId="root",
        receiverThreadIds=["child"],
        agentsStates=states,
    )
    if foreign:
        assert isinstance(s.error, native.PilotNativeRunError)
        return
    _finish(s)
    assert s.report() == "actual child receipt"


def test_missing_authorization_prevents_preflight_or_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected(*args: Any, **kwargs: Any) -> None:
        pytest.fail("未授权调用开始核对现场")

    monkeypatch.setattr(native, "require_pilot_host", lambda: None)
    monkeypatch.setattr(native, "_approved_context", unexpected)
    with pytest.raises(ValueError, match="缺少有效授权"):
        native.run_pilot_native_role(
            "a" * 32, stage="tester", message="任务", authorized=False, on_started=lambda: None
        )


@pytest.mark.parametrize(
    ("profile", "reported_profile", "sandbox", "raises"),
    [
        (":read-only", ":read-only", {"type": "readOnly"}, False),
        (":workspace", ":workspace", {"type": "workspaceWrite"}, False),
        (
            ":workspace",
            ":workspace",
            {"type": "workspaceWrite", "writableRoots": [], "networkAccess": False},
            False,
        ),
        (
            ":workspace",
            ":workspace",
            {"type": "workspaceWrite", "writableRoots": [str(native._ROOT.parent)]},
            True,
        ),
        (":danger-full-access", ":danger-full-access", {"type": "dangerFullAccess"}, False),
        (":danger-full-access", ":workspace", {"type": "dangerFullAccess"}, True),
        (":danger-full-access", ":danger-full-access", {"type": "workspaceWrite"}, True),
    ],
)
def test_launch_requires_effective_permission_profile_and_sandbox(
    profile: str, reported_profile: str, sandbox: dict[str, Any], raises: bool
) -> None:
    session = native._Session("tester", profile, "approved message", lambda: None)
    _reply(session, 1)
    _reply(session, 2, config={"mcp_servers": {"inherited": {"enabled": False}}})
    assert json.loads(session.outgoing.splitlines()[-1])["params"]["permissions"] == profile
    _reply(
        session,
        3,
        thread={"id": "root", "ephemeral": True},
        cwd=str(native._ROOT),
        runtimeWorkspaceRoots=[str(native._ROOT)],
        approvalPolicy="never",
        activePermissionProfile={"id": reported_profile},
        sandbox=sandbox,
    )
    assert isinstance(session.error, native.PilotNativeRunError) is raises
    assert (session.root == "root") is not raises
    assert (4 in session.pending) is not raises


def test_effective_mcp_gate_rejects_inherited_enabled_server() -> None:
    session = native._Session("tester", ":workspace", "approved message", lambda: None)
    _reply(session, 1)
    _reply(session, 2, config={"mcp_servers": {"inherited": {"enabled": True}}})
    assert isinstance(session.error, native.PilotNativeRunError)
    assert "MCP" in str(session.error)
    assert all(
        json.loads(message).get("method") != "thread/start"
        for message in session.outgoing.splitlines()
    )


def test_launch_disables_inherited_mcp_using_actual_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = {"CODEX_CHILD_TEST": "1"}
    overrides: list[str] = []

    def list_servers(
        args: list[str], cwd: Path, child_env: dict[str, str], timeout: int
    ) -> list[str]:
        assert args[0] == "fake-codex" and "mcp_servers={}" in args
        assert ("--disable", "shell_tool") in tuple(zip(args, args[1:], strict=False))
        assert cwd == native._ROOT and child_env is env and timeout == 600
        overrides.extend(("-c", "mcp_servers.inherited.enabled=false"))
        return overrides

    def open_process(args: list[str], **options: Any) -> None:
        assert args[-2:] == overrides
        assert options["env"] is env
        raise OSError

    monkeypatch.setattr(native, "require_pilot_host", lambda: None)
    monkeypatch.setattr(native, "_approved_context", lambda *args: {})
    monkeypatch.setattr(
        native, "get_development_settings", lambda: SimpleNamespace(enabled=True, logging=None)
    )
    monkeypatch.setattr(native, "configure_llm_logging", lambda _: None)
    monkeypatch.setattr(native, "resolve_codex_cli", lambda _: "fake-codex")
    monkeypatch.setattr(native, "build_child_environment", lambda: env)
    monkeypatch.setattr(native, "_pilot_mcp_overrides", list_servers)
    monkeypatch.setattr(subprocess, "Popen", open_process)
    with pytest.raises(native.PilotNativeRunError, match="无法核实原生进程"):
        native.run_pilot_native_role(
            "a" * 32, stage="manager", message="任务", authorized=True, on_started=lambda: None
        )


def test_manager_never_accepts_full_access(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(native, "require_pilot_host", lambda: None)
    with pytest.raises(ValueError, match="缺少有效授权"):
        native.run_pilot_native_role(
            "a" * 32,
            stage="manager",
            message="任务",
            authorized=True,
            on_started=lambda: None,
            permission_profile=":danger-full-access",
        )


def test_native_round_uses_the_bound_developer_call(monkeypatch: pytest.MonkeyPatch) -> None:
    task_id, initial_call, repair_call = "a" * 32, "b" * 32, "c" * 32
    current = PilotDeveloperRun(task_id=task_id, call_id=repair_call)
    initial = current.model_copy(update={"call_id": initial_call})
    test = PilotTesterRun(
        task_id=task_id,
        call_id="d" * 32,
        developer_call_id=repair_call,
        candidate_tree="e" * 40,
        check_ids=("python",),
    )

    def history(*, task_id: str) -> tuple[SimpleNamespace, ...]:
        assert task_id == current.task_id
        return (SimpleNamespace(round_number=2, repair_call_id=repair_call),)

    monkeypatch.setattr(native, "find_pilot_repair_history", history)
    assert native._native_round(None) == 0
    assert native._native_round(initial) == 0
    assert native._native_round(current) == native._native_round(test) == 2


@pytest.mark.parametrize("has_protocol_error", [False, True])
def test_metrics_write_failure_preserves_bound_role_result(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], has_protocol_error: bool
) -> None:
    def exchange(child: Any, session: native._Session, timeout: float) -> None:
        verified = _start()
        _bind(verified)
        _usage(verified, 12, 2, 3)
        session.bound, session.turn = verified.bound, verified.turn
        if has_protocol_error:
            raise native.PilotNativeRunError("original protocol error")
        _item(
            verified,
            "item/completed",
            id="report",
            type="agentMessage",
            phase="final_answer",
            text="actual child receipt",
        )
        _finish(verified)
        session.__dict__.update(verified.__dict__)

    def log_failure(*args: Any) -> None:
        raise RuntimeError("sensitive handler error")

    monkeypatch.setattr(native, "require_pilot_host", lambda: None)
    monkeypatch.setattr(native, "_approved_context", lambda *args: {})
    monkeypatch.setattr(
        native, "get_development_settings", lambda: SimpleNamespace(enabled=True, logging=None)
    )
    monkeypatch.setattr(native, "configure_llm_logging", lambda _: None)
    monkeypatch.setattr(native, "resolve_codex_cli", lambda _: "fake-codex")
    monkeypatch.setattr(native, "_pilot_mcp_overrides", lambda *args: [])
    monkeypatch.setattr(
        subprocess, "Popen", lambda *a, **kw: nullcontext(SimpleNamespace(poll=lambda: 0))
    )
    monkeypatch.setattr(native, "_exchange", exchange)
    monkeypatch.setattr(native, "log_pilot_native_metrics", log_failure)
    expectation = (
        pytest.raises(native.PilotNativeRunError, match="original protocol error")
        if has_protocol_error
        else nullcontext()
    )
    with expectation:
        report = native.run_pilot_native_role(
            "a" * 32, stage="tester", message="任务", authorized=True, on_started=lambda: None
        )
        assert report == "actual child receipt"
    assert capsys.readouterr().err.splitlines() == ["WARNING | 未确认原生角色计量日志写入"]


def test_no_registered_host_task_never_launches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(native, "require_pilot_host", lambda: None)
    monkeypatch.setattr(native, "get_pilot_owner", lambda: "b" * 32)
    monkeypatch.setattr(native, "read_task_store", lambda: nullcontext(None))
    with pytest.raises(PermissionError, match="无法核实原工作台提交或宿主"):
        native.run_pilot_native_role(
            "a" * 32, stage="tester", message="任务", authorized=True, on_started=lambda: None
        )
