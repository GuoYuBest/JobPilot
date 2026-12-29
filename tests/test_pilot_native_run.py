"""真实 App Server 消息结构的离线协议回归。"""

import json
import os
import shutil
import subprocess
import tomllib
from collections.abc import Callable
from contextlib import nullcontext
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal
from unittest.mock import Mock

import pytest
from test_pilot_developer import _claim_test, _ready_test_worktree
from test_pilot_developer import developer_project as developer_project

from workbench.logger import llm_log
from workbench.models import codex_catalog
from workbench.models.codex_workspace import read_native_role_definition
from workbench.workflow import confirm_delivery, pilot_developer, pilot_quality_bridge, task_store
from workbench.workflow import pilot_native_run as native
from workbench.workflow.agent_settings import (
    RoleSettings,
    freeze_task_agent_settings,
    read_agent_settings,
    save_agent_settings,
    verify_agent_settings,
)
from workbench.workflow.pilot_developer import PilotDeveloperRun
from workbench.workflow.pilot_review import PilotReviewRun
from workbench.workflow.pilot_test_checks import PILOT_CHECK_COMMAND
from workbench.workflow.pilot_tester import (
    PilotTesterRun,
    find_pilot_tester_run,
    record_pilot_tester_stage,
)


def _send(session: native._Session, **event: Any) -> None:
    session.receive(json.dumps(event).encode())


def _reply(session: native._Session, rpc_id: int, **result: Any) -> None:
    _send(session, id=rpc_id, result=result)


def _notice(session: native._Session, method: str, **params: Any) -> None:
    _send(session, method=method, params=params)


_REVIEW_COMMAND = (
    f"git --no-pager --no-replace-objects diff --no-ext-diff --no-textconv {'a' * 40} {'b' * 40}"
)


def _start(
    callback: Callable[[], None] = lambda: None,
    *,
    stage: Literal["tester", "reviewer"] = "tester",
    expected_model: str | None = None,
    expected_effort: str | None = None,
) -> native._Session:
    reviewer = stage == "reviewer"
    profile = ":read-only" if reviewer else ":workspace"
    s = native._Session(
        stage,
        profile,
        "approved message",
        callback,
        review_command=_REVIEW_COMMAND if reviewer else None,
        expected_model=expected_model,
        expected_effort=expected_effort,
    )
    _reply(s, 1)
    _reply(s, 2, config={})
    _reply(
        s,
        3,
        thread={"id": "root", "ephemeral": True},
        cwd=str(native._ROOT),
        runtimeWorkspaceRoots=[str(native._ROOT)],
        approvalPolicy="never",
        activePermissionProfile={"id": profile},
        sandbox={"type": "readOnly" if reviewer else "workspaceWrite"},
    )
    _notice(s, "turn/started", threadId="root", turn={"id": "root-turn"})
    _reply(s, 4, turn={"id": "root-turn"})
    _notice(
        s, "turn/started", threadId="child", turn={"id": "child-turn", "rootTurnId": "root-turn"}
    )
    assert s.error is None
    return s


def _bind(
    s: native._Session,
    *,
    role: str = "pilot_tester",
    parent: str = "root",
    model: str | None = None,
    effort: str | None = None,
) -> None:
    _reply(
        s,
        5,
        thread={
            "id": "child",
            "parentThreadId": parent,
            "agentRole": role,
            "model": model,
            "reasoningEffort": effort,
            "source": {
                "subAgent": {"thread_spawn": {"parent_thread_id": "root", "agent_role": s.role}}
            },
        },
    )


@pytest.mark.parametrize(
    ("model", "effort", "accepted"),
    [
        ("gpt-test", "high", True),
        ("gpt-other", "high", False),
        ("gpt-test", "low", False),
        ("gpt-test", None, False),
    ],
)
def test_settings_require_the_bound_childs_verified_model_and_effort(
    model: str, effort: str | None, accepted: bool
) -> None:
    calls: list[bool] = []
    session = _start(lambda: calls.append(True), expected_model="gpt-test", expected_effort="high")
    _bind(session, model=model, effort=effort)
    assert session.bound is accepted
    assert calls == ([True] if accepted else [])
    assert isinstance(session.error, native.PilotNativeRunError) is not accepted


def test_settings_require_temporary_role_registration_before_thread_start(tmp_path: Path) -> None:
    session = native._Session("tester", ":workspace", "approved material", lambda: None)
    session.expected_role_file = tmp_path / "pilot-tester.toml"
    _reply(session, 1)
    _reply(session, 2, config={"agents": {"pilot_tester": {"config_file": "other.toml"}}})
    assert isinstance(session.error, native.PilotNativeRunError)
    assert not session.root


@pytest.mark.parametrize("stage", ["manager", "developer", "tester", "reviewer"])
def test_temporary_role_preserves_original_instructions_and_features(
    stage: Literal["manager", "developer", "tester", "reviewer"], tmp_path: Path
) -> None:
    original_file, before = read_native_role_definition(f"pilot_{stage}")
    original = original_file.read_bytes()
    override, inherits_model = native._write_role_override(
        stage,
        RoleSettings(model="gpt-test", effort="high"),
        tmp_path,
    )
    after = tomllib.loads(override.read_text(encoding="utf-8"))
    assert override.parent == tmp_path
    assert original_file.read_bytes() == original
    assert inherits_model
    assert after.pop("model_reasoning_effort") == "high"
    assert after == before


def test_unverified_manual_role_cannot_sign_configured_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        native,
        "_task_role_settings",
        lambda *args: (7, RoleSettings(model="gpt-test", effort="high")),
    )
    with pytest.raises(PermissionError):
        native.require_verified_native_launch("a" * 32, "developer", "b" * 32)
    token = native._VERIFIED_ROLE_LAUNCH.set(("a" * 32, "developer", "b" * 32))
    try:
        native.require_verified_native_launch("a" * 32, "developer", "b" * 32)
        with pytest.raises(PermissionError):
            native.require_verified_native_launch("a" * 32, "developer", "c" * 32)
    finally:
        native._VERIFIED_ROLE_LAUNCH.reset(token)


def test_raw_bridge_rejects_configured_tester_before_start_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        native,
        "_task_role_settings",
        lambda *args: (7, RoleSettings(model="gpt-test", effort="high")),
    )
    transcript = StringIO()
    host = pilot_quality_bridge._Host(StringIO(), transcript)
    tester = PilotTesterRun(
        task_id="a" * 32,
        call_id="b" * 32,
        developer_call_id="c" * 32,
        candidate_tree="d" * 40,
        check_ids=("fixed",),
    )
    with pytest.raises(PermissionError):
        host.test(tester, "unused", lambda: pytest.fail("定制角色不得走外部启动"))
    assert transcript.getvalue() == ""


def test_configured_reviewer_uses_verified_child_and_removes_temp_definition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = PilotReviewRun(
        task_id="a" * 32,
        call_id="b" * 32,
        developer_call_id="c" * 32,
        test_call_id="d" * 32,
        candidate_tree="b" * 40,
    )
    original = native._REVIEWER_FILE.read_bytes()
    evidence: list[tuple[object, ...]] = []
    files: list[Path] = []
    settings = RoleSettings(model="gpt-test", effort="high")

    def open_process(args: list[str], **kwargs: Any) -> nullcontext[SimpleNamespace]:
        prefix = "agents.pilot_reviewer.config_file="
        (setting,) = [option for option in args if option.startswith(prefix)]
        assert all(
            index + 1 < len(args) and "=" in args[index + 1]
            for index, option in enumerate(args)
            if option == "-c"
        )
        temporary = Path(json.loads(setting[len(prefix) :]))
        files.append(temporary)
        configured = tomllib.loads(temporary.read_text(encoding="utf-8"))
        assert configured == tomllib.loads(original.decode()) | {"model_reasoning_effort": "high"}
        assert temporary != native._REVIEWER_FILE
        return nullcontext(SimpleNamespace(poll=lambda: 0))

    def exchange(child: Any, session: native._Session, timeout: float) -> None:
        _reply(session, 1)
        _reply(session, 2, config={"agents": {"pilot_reviewer": {"config_file": str(files[-1])}}})
        _reply(
            session,
            3,
            thread={"id": "root", "ephemeral": True},
            cwd=str(native._ROOT),
            runtimeWorkspaceRoots=[str(native._ROOT)],
            approvalPolicy="never",
            activePermissionProfile={"id": ":read-only"},
            sandbox={"type": "readOnly"},
            model="gpt-test",
        )
        _notice(session, "turn/started", threadId="root", turn={"id": "root-turn"})
        _reply(session, 4, turn={"id": "root-turn"})
        _notice(
            session,
            "turn/started",
            threadId="child",
            turn={"id": "child-turn", "rootTurnId": "root-turn"},
        )
        _bind(session, role="pilot_reviewer", model="gpt-test", effort="high")
        _item(
            session,
            "item/completed",
            id="report",
            type="agentMessage",
            phase="final_answer",
            text='{"status":"blocked"}',
        )
        _finish(session)

    def on_started() -> None:
        native.require_verified_native_launch(run.task_id, "reviewer", run.call_id)
        evidence.append(("started",))

    monkeypatch.setattr(native, "require_pilot_host", lambda: None)
    monkeypatch.setattr(
        native,
        "_approved_context",
        lambda *args: {"baseline_commit": "a" * 40, "immutable_diff_command": _REVIEW_COMMAND},
    )
    monkeypatch.setattr(native, "_complete_review_patch", lambda *args: None)
    monkeypatch.setattr(native, "_task_role_settings", lambda *args: (7, settings))
    monkeypatch.setattr(codex_catalog, "agent_effort_options", lambda _: ("gpt-test", ("high",)))
    monkeypatch.setattr(
        native, "get_development_settings", lambda: SimpleNamespace(enabled=True, logging=None)
    )
    monkeypatch.setattr(native, "configure_llm_logging", lambda _: None)
    monkeypatch.setattr(native, "resolve_codex_cli", lambda _: "fake-codex")
    monkeypatch.setattr(native, "build_child_environment", dict)
    monkeypatch.setattr(native, "_pilot_mcp_overrides", lambda *args: [])
    monkeypatch.setattr(llm_log, "log_pilot_role_settings", lambda *args: evidence.append(args))
    monkeypatch.setattr(subprocess, "Popen", open_process)
    monkeypatch.setattr(native, "_exchange", exchange)
    assert (
        native.run_pilot_native_role(
            run.task_id,
            stage="reviewer",
            message="虚构审查",
            authorized=True,
            on_started=on_started,
            run=run,
            on_truncated_review=lambda _: None,
        )
        == '{"status":"blocked"}'
    )
    assert evidence == [("started",), (run.task_id, "pilot_reviewer", 7, "high")]
    assert not files[0].exists()
    assert native._REVIEWER_FILE.read_bytes() == original


@pytest.mark.parametrize("mode", ["configured", "default", "historical"])
def test_tester_start_persistence_requires_verified_configured_launch(
    developer_project: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    developer_run = _ready_test_worktree(developer_project)
    run = _claim_test(developer_run)
    if mode != "default":
        if mode == "configured":
            monkeypatch.setattr(
                codex_catalog, "agent_effort_options", lambda _: ("gpt-test", ("high",))
            )
            save_agent_settings(
                "pilot_tester", RoleSettings(model="gpt-test", effort="high"), revision=0
            )
        snapshot = read_agent_settings()
        verify_agent_settings(snapshot)
        with task_store.lock_task_store() as db, db:
            db.execute("DELETE FROM pilot_agent_settings WHERE task_id=?", (run.task_id,))
            if mode == "configured":
                freeze_task_agent_settings(db, run.task_id, verified_snapshot=snapshot)

    if mode == "configured":
        foreign_id = "f" * 32
        rejected: tuple[tuple[str, native._RoleStage, str] | None, ...] = (
            None,
            (foreign_id, "tester", run.call_id),
            (run.task_id, "developer", run.call_id),
            (run.task_id, "tester", foreign_id),
        )
        for evidence in rejected:
            token = native._VERIFIED_ROLE_LAUNCH.set(evidence)
            try:
                with pytest.raises(PermissionError, match="须用可信原生入口"):
                    record_pilot_tester_stage(run=run, status="started")
            finally:
                native._VERIFIED_ROLE_LAUNCH.reset(token)
            claimed = find_pilot_tester_run(task_id=run.task_id)
            assert claimed is not None and claimed.run == run and claimed.state == "claimed"

    evidence = (run.task_id, "tester", run.call_id) if mode == "configured" else None
    token = native._VERIFIED_ROLE_LAUNCH.set(evidence)
    try:
        record_pilot_tester_stage(run=run, status="started")
    finally:
        native._VERIFIED_ROLE_LAUNCH.reset(token)
    started = find_pilot_tester_run(task_id=run.task_id)
    assert started is not None and started.run == run and started.state == "started"


def test_bundled_catalog_uses_exact_model_and_ordinary_effort() -> None:
    catalog = json.dumps(
        {
            "models": [
                {"slug": "gpt-other", "supported_reasoning_levels": [{"effort": "medium"}]},
                {
                    "slug": "gpt-test",
                    "supported_reasoning_levels": [
                        {"effort": "high"},
                        {"effort": "ultra"},
                        {"effort": "low"},
                    ],
                },
            ]
        }
    ).encode()
    assert codex_catalog._bundled_efforts(catalog, "gpt-test") == ("low", "high")
    assert codex_catalog._bundled_efforts(catalog, "gpt") == ()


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


@pytest.mark.parametrize(
    ("command", "code", "output", "status", "accepted"),
    [
        (_REVIEW_COMMAND, 0, "diff --git a/a b/a", "passed", True),
        (
            f'powershell.exe -NoProfile -Command "{_REVIEW_COMMAND}"',
            0,
            "diff --git a/a b/a",
            "defects",
            True,
        ),
        (_REVIEW_COMMAND, 1, "diff --git a/a b/a", "passed", False),
        (_REVIEW_COMMAND, 0, "", "passed", False),
        (_REVIEW_COMMAND, 0, "diff --git a/a b/a\nforged", "passed", False),
        (_REVIEW_COMMAND + " | Out-Null", 0, "diff --git a/a b/a", "passed", False),
        (_REVIEW_COMMAND.replace("b" * 40, "c" * 40), 0, "diff --git a/a b/a", "passed", False),
        ("", 0, "", "blocked", True),
        ("", 0, "", "defects", False),
    ],
)
def test_reviewer_verdict_requires_immutable_diff_from_bound_child(
    command: str, code: int, output: str, status: str, accepted: bool
) -> None:
    s = _start(stage="reviewer")
    s.review_patch = "diff --git a/a b/a"
    _bind(s, role="pilot_reviewer")
    if command:
        _item(
            s,
            "item/completed",
            id="diff",
            type="commandExecution",
            command=command,
            status="completed",
            cwd=str(native._ROOT),
            exitCode=code,
            aggregatedOutput=output,
        )
    report = json.dumps({"status": status})
    _item(
        s,
        "item/completed",
        id="report",
        type="agentMessage",
        phase="final_answer",
        text=report,
    )
    _finish(s)
    if accepted:
        assert s.report() == report
    else:
        with pytest.raises(native.PilotNativeRunError, match="读取原候选"):
            s.report()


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


@pytest.mark.parametrize("stage", ["manager", "reviewer"])
def test_read_only_roles_never_accept_full_access(
    monkeypatch: pytest.MonkeyPatch, stage: Literal["manager", "reviewer"]
) -> None:
    monkeypatch.setattr(native, "require_pilot_host", lambda: None)
    with pytest.raises(ValueError, match="缺少有效授权"):
        native.run_pilot_native_role(
            "a" * 32,
            stage=stage,
            message="任务",
            authorized=True,
            on_started=lambda: None,
            permission_profile=":danger-full-access",
            full_access_authorized=True,
        )


@pytest.mark.parametrize("stage", ["developer", "tester"])
def test_general_authorization_does_not_permit_full_access(
    monkeypatch: pytest.MonkeyPatch, stage: Literal["developer", "tester"]
) -> None:
    approved_context = Mock()
    monkeypatch.setattr(native, "require_pilot_host", lambda: None)
    monkeypatch.setattr(native, "_approved_context", approved_context)
    with pytest.raises(ValueError, match="缺少有效授权"):
        native.run_pilot_native_role(
            "a" * 32,
            stage=stage,
            message="任务",
            authorized=True,
            on_started=lambda: None,
            permission_profile=":danger-full-access",
        )
    approved_context.assert_not_called()


@pytest.mark.parametrize("mode", ["passed", "failed", "timeout"])
def test_tester_preflight_uses_identical_sandbox_and_approved_command(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    role_file = native._ROOT / "workbench/agents/pilot-tester.toml"
    role = tomllib.loads(role_file.read_text(encoding="utf-8"))
    assert " ".join(PILOT_CHECK_COMMAND) in role["developer_instructions"]

    def probe(root: Path, command: Callable[[str, str], bool]) -> bool:
        assert root == native._ROOT
        return command("pilot-sandbox-" + "a" * 32, "preflight")

    def execute(args: list[str], **options: Any) -> subprocess.CompletedProcess[bytes]:
        assert args == [
            "fake-codex",
            "sandbox",
            "-P",
            ":workspace",
            "-C",
            str(native._ROOT),
            "-c",
            "sandbox_workspace_write.network_access=false",
            "--",
            *PILOT_CHECK_COMMAND,
            "pilot-sandbox-" + "a" * 32,
            "preflight",
        ]
        assert options["env"] == {"JOBPILOT_CODEX_CHILD": "1"}
        assert options["stdin"] == options["stderr"] == subprocess.DEVNULL
        assert options["timeout"] == 20
        if mode == "timeout":
            raise subprocess.TimeoutExpired(args, 20)
        return subprocess.CompletedProcess(args, 0 if mode == "passed" else 2, b"passed\r\n")

    monkeypatch.setattr(native, "require_pilot_host", lambda: None)
    monkeypatch.setattr(native, "get_development_settings", lambda: SimpleNamespace(enabled=True))
    monkeypatch.setattr(native, "resolve_codex_cli", lambda _: "fake-codex")
    monkeypatch.setattr(native, "build_child_environment", lambda: {"JOBPILOT_CODEX_CHILD": "1"})
    monkeypatch.setattr(native, "probe_pilot_check_mailbox", probe)
    monkeypatch.setattr(subprocess, "run", execute)
    assert native.preflight_pilot_tester() is (mode == "passed")


def test_reviewer_starts_in_read_only_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    def open_process(args: list[str], **options: Any) -> nullcontext[SimpleNamespace]:
        assert (
            f"agents.pilot_reviewer.config_file={json.dumps(native._REVIEWER_FILE.as_posix())}"
            in args
        )
        assert "sandbox_workspace_write.network_access=false" in args
        return nullcontext(SimpleNamespace(poll=lambda: 0))

    def exchange(child: Any, session: native._Session, timeout: float) -> None:
        assert session.profile == ":read-only" and session.role == "pilot_reviewer"
        raise native.PilotNativeRunError("verified reviewer setup")

    monkeypatch.setattr(native, "require_pilot_host", lambda: None)
    monkeypatch.setattr(native, "_approved_context", lambda *args: {})
    monkeypatch.setattr(
        native, "get_development_settings", lambda: SimpleNamespace(enabled=True, logging=None)
    )
    monkeypatch.setattr(native, "configure_llm_logging", lambda _: None)
    monkeypatch.setattr(native, "resolve_codex_cli", lambda _: "fake-codex")
    monkeypatch.setattr(native, "build_child_environment", dict)
    monkeypatch.setattr(native, "_pilot_mcp_overrides", lambda *args: [])
    monkeypatch.setattr(subprocess, "Popen", open_process)
    monkeypatch.setattr(native, "_exchange", exchange)
    with pytest.raises(native.PilotNativeRunError, match="verified reviewer setup"):
        native.run_pilot_native_role(
            "a" * 32, stage="reviewer", message="任务", authorized=True, on_started=lambda: None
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


def test_developer_start_rechecks_writes_after_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    run = PilotDeveloperRun(task_id="a" * 32, call_id="b" * 32)
    launch = Mock()
    monkeypatch.setattr(native, "require_pilot_host", lambda: None)
    monkeypatch.setattr(native, "_approved_context", lambda *args: {})
    monkeypatch.setattr(native, "_native_round", lambda _: 0)
    monkeypatch.setattr(
        native,
        "get_development_settings",
        lambda: SimpleNamespace(enabled=True, allow_writes=False),
    )
    monkeypatch.setattr(subprocess, "Popen", launch)
    with pytest.raises(PermissionError, match="写入"):
        native.run_pilot_native_role(
            run.task_id,
            stage="developer",
            message="任务",
            authorized=True,
            on_started=Mock(),
            run=run,
        )
    launch.assert_not_called()


def test_native_developer_context_uses_the_shared_launch_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = PilotDeveloperRun(task_id="a" * 32, call_id="b" * 32)
    check = Mock(return_value=("README.md",))
    monkeypatch.setattr(pilot_developer, "verify_pilot_developer_launch", check)
    assert native._approved_context(run.task_id, "developer", run, None) == (
        run.model_dump() | {"allowed_paths": ["README.md"]}
    )
    check.assert_called_once_with(run=run, authorized=True)
    check.side_effect = PermissionError("工作台开发写入权限未启用")
    with pytest.raises(PermissionError, match="写入"):
        native._approved_context(run.task_id, "developer", run, None)


@pytest.mark.parametrize(
    ("is_large", "aggregate", "segments_sent", "should_accept"),
    [
        (False, "prefix", "complete", False),
        (False, "complete", "missing", False),
        (False, "complete", "duplicate", False),
        (False, "complete", "wrong_output", False),
        (False, "complete", "wrong_cwd", False),
        (False, "complete", "wrong_command", False),
        (False, "complete", "wrong_exit_code", False),
        (False, "complete", "complete", True),
        (True, "wrong_output", "complete", False),
        (True, "wrong_command", "complete", False),
        (True, "prefix", "missing", False),
        (True, "prefix", "early", False),
        (True, "prefix", "root", False),
        (True, "prefix", "wrong_output", False),
        (True, "prefix", "incremental", True),
        (True, "prefix", "complete", True),
    ],
)
def test_reviewer_recovery_requires_exact_full_bound_evidence(
    is_large: bool,
    aggregate: str,
    segments_sent: str,
    should_accept: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _start(stage="reviewer")
    patch = "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-old\n+candidate\n"
    monkeypatch.setattr(native, "_MAX_SEGMENT_BYTES", 36)
    segments = native._review_segments(_REVIEW_COMMAND, patch)
    assert segments is not None and len(segments.commands) == 2
    session.review_patch = patch
    session.recovery_segments = segments.commands
    session.allow_review_prefix = is_large
    _bind(session, role="pilot_reviewer")
    first, second = segments.commands.items()
    if segments_sent == "early":
        _item(
            session,
            "item/completed",
            id="too-early",
            type="commandExecution",
            status="completed",
            cwd=str(native._ROOT),
            exitCode=0,
            command=second[0],
            aggregatedOutput=second[1],
        )
    _item(
        session,
        "item/completed",
        root=True,
        id="material",
        type="userMessage",
        content=[{"type": "text", "text": f"approved material: BEGIN\n{patch}END"}],
    )
    _item(
        session,
        "item/completed",
        id="tool",
        type="commandExecution",
        status="completed",
        cwd=str(native._ROOT),
        exitCode=0,
        command=_REVIEW_COMMAND + " | Out-Null"
        if aggregate == "wrong_command"
        else _REVIEW_COMMAND,
        aggregatedOutput={
            "complete": native._POWERSHELL_LOGIN_DIAGNOSTIC + patch,
            "prefix": patch[:23],
            "wrong_output": patch[:20] + "forged",
            "wrong_command": patch,
        }[aggregate],
    )
    if segments_sent == "duplicate":
        second = first
    for index, (command, output) in enumerate((first, second)):
        if index == 1:
            if segments_sent in ("missing", "early", "root"):
                continue
            if segments_sent in ("wrong_output", "incremental"):
                output = output[:-2]
            if segments_sent == "wrong_command":
                command += " | Out-Null"
        _item(
            session,
            "item/completed",
            id=f"segment-{index}",
            type="commandExecution",
            status="completed",
            cwd=(
                str(native._ROOT.parent)
                if index == 1 and segments_sent == "wrong_cwd"
                else str(native._ROOT)
            ),
            exitCode=1 if index == 1 and segments_sent == "wrong_exit_code" else 0,
            command=f'powershell.exe -NoProfile -Command "{command}"',
            aggregatedOutput=output.replace("\n", "\r\n"),
        )
    if segments_sent == "incremental":
        assert session.recovery_segments_seen == {first[0]}
        _item(
            session,
            "item/completed",
            id="segment-1-retry",
            type="commandExecution",
            status="completed",
            cwd=str(native._ROOT),
            exitCode=0,
            command=second[0],
            aggregatedOutput=second[1],
        )
    if segments_sent == "root":
        # The coordinator's forwarded claims cannot fill the gap in the child turn.
        _item(
            session,
            "item/completed",
            root=True,
            id="forwarded",
            type="userMessage",
            content=[{"type": "text", "text": f"{second[0]}\n{second[1]}"}],
        )
    _item(
        session,
        "item/completed",
        id="report",
        type="agentMessage",
        phase="final_answer",
        text='{"status":"passed"}',
    )
    _finish(session)
    assert session.review_output_complete is (aggregate == "complete")
    assert session.review_output_incomplete is (aggregate == "prefix")
    if should_accept:
        assert session.report() == '{"status":"passed"}'
    else:
        with pytest.raises(native.PilotNativeRunError, match="Git 差异"):
            session.report()


def test_reviewer_segments_use_complete_utf8_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(native, "_MAX_SEGMENT_BYTES", 14)
    patch = "diff\n中文\n\nsecond line\n"
    segments = native._review_segments(_REVIEW_COMMAND, patch)
    assert segments is not None
    assert tuple(segments.commands.values()) == ("diff\n中文\n\n", "second line\n")
    assert segments.byte_ranges == ((0, 13), (13, 25))
    assert [
        command.removesuffix(f" {_REVIEW_COMMAND}").rsplit("' ", 1)[1]
        for command in segments.commands
    ] == [
        "0 13",
        "13 25",
    ]
    assert native._review_segments(_REVIEW_COMMAND, "中文" * 3 + "\n") is None
    assert native._review_segments(_REVIEW_COMMAND, "missing final newline") is None
    monkeypatch.setattr(native, "_MAX_REVIEW_SEGMENTS", 1)
    assert native._review_segments(_REVIEW_COMMAND, patch) is None


@pytest.mark.parametrize("size", [160 * 1024, 192 * 1024])
def test_large_review_budget_and_segments_cover_exact_utf8_patch(size: int) -> None:
    header = "diff --git a/a b/a\n"
    line = "+" + "中文" * 100 + "x" * 422 + "\n"
    count, rest = divmod(size - len(header.encode("utf-8")), len(line.encode("utf-8")))
    patch = header + line * count + "x" * (rest - 1) + "\n"
    segments = native._review_segments(_REVIEW_COMMAND, patch)

    assert segments is not None
    assert 1 < len(segments.commands) <= 32
    assert segments.byte_ranges[0][0] == 0 and segments.byte_ranges[-1][1] == size
    for (start, end), (command, output) in zip(
        segments.byte_ranges, segments.commands.items(), strict=True
    ):
        assert end - start <= 8192
        assert command == segments.command_template.replace(
            " __START__ __END__ ", f" {start} {end} "
        )
        assert output.encode("utf-8") == patch.encode("utf-8")[start:end]
    assert "".join(segments.commands.values()) == patch
    review = Mock()
    assert native.PilotReviewEvidence(review, patch).output_token_budget == 100_000


def test_review_diff_uses_only_git_outside_repository(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repository = tmp_path / "candidate"
    repository.mkdir()
    candidate_git = repository / "git.exe"
    candidate_git.touch()
    monkeypatch.setattr(native, "_ROOT", repository)
    monkeypatch.setattr(shutil, "which", lambda _name: str(candidate_git))
    with pytest.raises(FileNotFoundError, match="仓库外"):
        native._immutable_review_diff("a" * 40, "b" * 40)
    with pytest.raises(FileNotFoundError, match="仓库外"):
        confirm_delivery._git_commit("status", root=repository)

    tool_dir = tmp_path / "Git Tools"
    tool_dir.mkdir()
    trusted_git = tool_dir / "git.exe"
    trusted_git.touch()
    monkeypatch.setattr(shutil, "which", lambda _name: str(trusted_git))
    command = native._immutable_review_diff("a" * 40, "b" * 40)
    assert trusted_git.resolve().as_posix() in command
    plan = native._review_segments(command, "diff --git a/fixture b/fixture\n")
    assert plan is not None and trusted_git.resolve().as_posix() in plan.command_template
    if os.name == "nt":
        assert command.startswith("& '")
        assert f"__START__ __END__ '{trusted_git.resolve().as_posix()}'" in plan.command_template


def test_large_review_rejects_an_oversized_line_or_excess_segments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    header = "diff --git a/a b/a\n"
    assert native._review_segments(_REVIEW_COMMAND, header + ("x" * 8192 + "\n") * 3) is None
    monkeypatch.setattr(native, "_MAX_LARGE_REVIEW_SEGMENTS", 2)
    assert native._review_segments(_REVIEW_COMMAND, header + "short\n" * 4000) is None


@pytest.mark.parametrize("size", [100, 16_384, 16_385, 160 * 1024, 192 * 1024, 192 * 1024 + 1])
def test_recovery_material_has_a_utf8_byte_limit(
    size: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    header = b"diff --git a/a b/a\n"
    data = header + b"+" * (size - len(header))
    read = Mock(return_value=SimpleNamespace(returncode=0, stdout=data, stderr=b""))
    monkeypatch.setattr(native, "_git_commit", read)
    patch = native._complete_review_patch("a" * 40, "b" * 40)
    if size <= 192 * 1024:
        assert patch == data.decode("utf-8")
    else:
        assert patch is None
    read.assert_called_once_with(
        "diff", "--no-ext-diff", "--no-textconv", "a" * 40, "b" * 40, root=native._ROOT
    )
