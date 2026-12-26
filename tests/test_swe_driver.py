"""模拟本机双向协议，不访问模型、凭据或存档。"""

import json
import subprocess
import sys
from collections import Counter
from contextlib import nullcontext
from hashlib import sha256
from pathlib import Path
from typing import Any
from unittest.mock import ANY, Mock, call, patch

import pytest

from backend.config import DevelopmentLogSettings, DevelopmentSettings, GemmaStages
from workbench.agents import Role
from workbench.capture import session as capture_session
from workbench.knowledge import runtime, sources, usage
from workbench.logger import (
    agent_call_context,
    configure_llm_logging,
    request_context,
    shutdown_llm_logging,
)
from workbench.logger.codex_events import CodexEvents
from workbench.logger.swe_usage import TurnMeter, measure_trial, start_meter
from workbench.models import codex_process, swe_driver
from workbench.models.codex_workspace import codex_command, evaluation_workspace
from workbench.models.native_usage import NativeUsage
from workbench.models.role_thread import NativeRoleThread, NativeThreadUsage
from workbench.models.swe_driver import PlanningStep, _Session, run_metered
from workbench.monitor.backend.monitor_events import MonitorEvent
from workbench.retrieval.project_ranking import retrieval_session
from workbench.tools import agent_tools, search_delivery, tool_cache
from workbench.tools.continuation import read_session
from workbench.tools.execution_evidence import collect_evidence
from workbench.tools.read_metrics import current_read_requests, measure_read_requests
from workbench.tools.tool_reply import decode_reply
from workbench.workflow import task_store
from workbench.workflow.chat_request import ChatRequest
from workbench.workflow.intent.task_state import (
    MonitoringInterruptedError,
    TaskCancelledError,
    TaskPersistenceError,
)


@pytest.fixture(autouse=True)
def task_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "tasks.sqlite3"
    monkeypatch.setattr(task_store, "_get_task_path", lambda: path)
    monkeypatch.setattr(swe_driver, "get_request_id", lambda: "a" * 32)
    return path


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


_NATIVE_THREAD_ID = "019a93a2-0000-7000-8000-000000000001"


def _native_handshake(root: Path, *, ephemeral: bool = False, write: bool = True) -> dict[str, Any]:
    return dict(
        _handshake(root, write),
        reasoningEffort="high",
        modelProvider="test",
        thread=dict(
            ephemeral=ephemeral,
            id=_NATIVE_THREAD_ID,
            status={"type": "idle"},
            cwd=str(root),
            canAcceptDirectInput=True,
            turns=[],
        ),
    )


def _native_session(
    root: Path,
    thread: NativeRoleThread | None,
    *,
    role: Role = Role.BACKEND_DEVELOPER,
    standard_tools: bool = False,
    write: bool = True,
) -> _Session:
    _, command = codex_command("codex", write, native_role=True)
    return _Session(
        [*command, "-"],
        root,
        b"prompt",
        CodexEvents(role),
        TurnMeter(role.value),
        native_role=True,
        role_thread=thread,
        standard_tools=standard_tools,
        evaluation=False,
    )


def _respond_to_session(session: _Session, number: int, result: dict[str, Any]) -> None:
    session.receive(json.dumps(dict(id=number, result=result)).encode())


def _notify_session(session: _Session, method: str, **params: Any) -> None:
    session.receive(
        json.dumps(dict(method=method, params=dict(threadId=_NATIVE_THREAD_ID, **params))).encode()
    )


def _complete_native_turn(session: _Session, number: int) -> None:
    turn_id = f"turn-{number}"
    _respond_to_session(session, 3, {"turn": {"id": turn_id}})
    _notify_session(session, "turn/started", turn={"id": turn_id})
    last = dict(inputTokens=35, cachedInputTokens=2, outputTokens=8, reasoningOutputTokens=3)
    total = {key: value * number for key, value in last.items()}
    _notify_session(
        session,
        "thread/tokenUsage/updated",
        turnId=turn_id,
        tokenUsage={"total": total, "last": last},
    )
    item = dict(type="agentMessage", id="finish", text="ok", phase="final_answer")
    _notify_session(session, "item/completed", turnId=turn_id, item=item)
    _notify_session(session, "turn/completed", turn={"id": turn_id, "status": "completed"})


@pytest.mark.parametrize("standard_tools", (False, True))
@pytest.mark.parametrize("ephemeral", (False, True))
def test_workbench_role_requires_ephemeral_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, standard_tools: bool, ephemeral: bool
) -> None:
    monkeypatch.setattr("workbench.models.codex_workspace._PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(swe_driver, "is_request_tracked", lambda _: True)
    with request_context("a" * 32), collect_evidence(Role.BACKEND_DEVELOPER):
        session = _native_session(tmp_path, None, standard_tools=standard_tools)
        assert session.args.count('model_reasoning_effort="high"') == 1
        _respond_to_session(session, 1, {})
        request = json.loads(session.pending.splitlines()[-1])
        assert request["method"] == "thread/start" and request["params"]["ephemeral"] is True
        assert ("dynamicTools" in request["params"]) is standard_tools
        if not ephemeral:
            with pytest.raises(ValueError, match="权限隔离"):
                _respond_to_session(session, 2, _native_handshake(tmp_path))
            assert b"turn/start" not in session.pending
            return
        _respond_to_session(session, 2, _native_handshake(tmp_path, ephemeral=True))
        assert json.loads(session.pending.splitlines()[-1])["params"]["effort"] == "high"
        _complete_native_turn(session, 1)
        assert session.events.has_completed and session.thread_usage is None


@pytest.mark.parametrize("standard_tools", (False, True))
def test_native_role_start_and_resume_keep_authority_and_count_current_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, standard_tools: bool
) -> None:
    monkeypatch.setattr("workbench.models.codex_workspace._PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(swe_driver, "is_request_tracked", lambda _: True)
    with request_context("a" * 32), collect_evidence(Role.BACKEND_DEVELOPER):
        first = _native_session(tmp_path, NativeRoleThread(), standard_tools=standard_tools)
        _respond_to_session(first, 1, {})
        request = json.loads(first.pending.splitlines()[-1])
        assert request["method"] == "thread/start"
        assert request["params"]["ephemeral"] is False
        assert ("dynamicTools" in request["params"]) is standard_tools
        assert first.args[first.args.index("multi_agent_v2") - 1] == "--disable"
        assert "agents.enabled=false" in first.args
        _respond_to_session(first, 2, _native_handshake(tmp_path))
        _complete_native_turn(first, 1)
        assert first.events.has_completed
        assert first.thread_usage == NativeThreadUsage(
            input_tokens=35,
            cached_input_tokens=2,
            output_tokens=8,
            context_tokens=43,
            reasoning_output_tokens=3,
        )

    source = NativeRoleThread(_NATIVE_THREAD_ID, first.thread_authority, first.thread_usage)
    with request_context("a" * 32), collect_evidence(Role.BACKEND_DEVELOPER):
        resumed = _native_session(tmp_path, source, standard_tools=standard_tools)
        _respond_to_session(resumed, 1, {})
        request = json.loads(resumed.pending.splitlines()[-1])
        assert request["method"] == "thread/resume"
        assert request["params"]["threadId"] == _NATIVE_THREAD_ID
        assert request["params"]["excludeTurns"] is True
        assert set(request["params"]).isdisjoint({"history", "path", "dynamicTools"})
        _respond_to_session(resumed, 2, _native_handshake(tmp_path))
        previous = dict(
            inputTokens=35, cachedInputTokens=2, outputTokens=8, reasoningOutputTokens=3
        )
        _notify_session(
            resumed, "thread/tokenUsage/updated", turnId="turn-1", tokenUsage={"total": previous}
        )
        assert not resumed.turn_id
        _complete_native_turn(resumed, 2)
        assert resumed.events.has_completed
        assert resumed.usage == first.usage
        assert resumed.thread_usage is not None and resumed.thread_usage.input_tokens == 70


@pytest.mark.parametrize(
    ("first_allowed", "legacy_receipt"), [(False, False), (True, False), (True, True)]
)
def test_native_tester_reuses_thread_when_frontend_verification_scope_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_allowed: bool, legacy_receipt: bool
) -> None:
    monkeypatch.setattr("workbench.models.codex_workspace._PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(swe_driver, "is_request_tracked", lambda _: True)
    monkeypatch.setattr(agent_tools, "is_request_tracked", lambda _: True)
    role = Role.TEST_ENGINEER
    request = "a" * 32
    with request_context(request), collect_evidence(role, frontend=first_allowed):
        first = _native_session(
            tmp_path,
            NativeRoleThread(register_frontend_check=not legacy_receipt),
            role=role,
            standard_tools=True,
        )
        _respond_to_session(first, 1, {})
        sent = json.loads(first.pending.splitlines()[-1])
        assert any(
            tool["name"] == "verify_frontend" for tool in sent["params"]["dynamicTools"][0]["tools"]
        )
        assert ("verify_frontend" in first.tool_names) is first_allowed
        _respond_to_session(first, 2, _native_handshake(tmp_path))
        _complete_native_turn(first, 1)

    source = NativeRoleThread(
        _NATIVE_THREAD_ID,
        first.thread_authority,
        first.thread_usage,
        register_frontend_check=not legacy_receipt,
    )
    with request_context(request), collect_evidence(role, frontend=not first_allowed):
        resumed = _native_session(tmp_path, source, role=role, standard_tools=True)
        _respond_to_session(resumed, 1, {})
        sent = json.loads(resumed.pending.splitlines()[-1])
        assert sent["method"] == "thread/resume" and "dynamicTools" not in sent["params"]
        _respond_to_session(resumed, 2, _native_handshake(tmp_path))
        assert resumed.thread_authority == first.thread_authority
        assert source.register_frontend_check
        assert ("verify_frontend" in resumed.tool_names) is not first_allowed
        if first_allowed:
            _respond_to_session(resumed, 3, {"turn": {"id": "turn-2"}})
            _notify_session(resumed, "turn/started", turn={"id": "turn-2"})
            with (
                patch.object(agent_tools, "call_tool") as tool,
                pytest.raises(ValueError, match="动态工具事件不匹配"),
            ):
                _notify_session(
                    resumed,
                    "item/started",
                    turnId="turn-2",
                    item=dict(
                        type="dynamicToolCall",
                        namespace="jobpilot",
                        id="frontend-check",
                        tool="verify_frontend",
                        arguments={},
                        status="inProgress",
                    ),
                )
            tool.assert_not_called()


@pytest.mark.parametrize(
    "fault", ("thread", "request", "role", "provider", "active", "tools", "ephemeral")
)
def test_native_role_resume_rejects_changed_scope_and_never_starts_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    monkeypatch.setattr("workbench.models.codex_workspace._PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(swe_driver, "is_request_tracked", lambda _: True)
    with request_context("a" * 32), collect_evidence(Role.BACKEND_DEVELOPER):
        first = _native_session(tmp_path, NativeRoleThread())
        _respond_to_session(first, 1, {})
        _respond_to_session(first, 2, _native_handshake(tmp_path))
        _complete_native_turn(first, 1)
    source = NativeRoleThread(_NATIVE_THREAD_ID, first.thread_authority, first.thread_usage)
    role = Role.FRONTEND_DEVELOPER if fault == "role" else Role.BACKEND_DEVELOPER
    request_id = "b" * 32 if fault == "request" else first.request_id
    monkeypatch.setattr(swe_driver, "get_request_id", lambda: request_id)
    with request_context(request_id), collect_evidence(role):
        resumed = _native_session(tmp_path, source, role=role, standard_tools=(fault == "tools"))
        assert (resumed.request_id == first.request_id) is (fault != "request")
        _respond_to_session(resumed, 1, {})
        handshake = _native_handshake(tmp_path, ephemeral=(fault == "ephemeral"))
        if fault == "thread":
            handshake["thread"]["id"] = _NATIVE_THREAD_ID[:-1] + "2"
        elif fault == "active":
            handshake["thread"]["status"] = {"type": "active", "activeFlags": []}
        elif fault == "provider":
            handshake["modelProvider"] = "other"
        with pytest.raises(ValueError, match="会话|隔离"):
            _respond_to_session(resumed, 2, handshake)
        assert b"turn/start" not in resumed.pending
        assert source.confirmed_thread_id is None


@pytest.mark.parametrize("moment", ("handshake", "write"))
@pytest.mark.parametrize("cancelled", (False, True))
@pytest.mark.parametrize("temporary", (False, True))
def test_native_role_rechecks_request_before_sending_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moment: str, cancelled: bool, temporary: bool
) -> None:
    monkeypatch.setattr("workbench.models.codex_workspace._PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(swe_driver, "is_request_tracked", lambda _: True)
    session = _native_session(tmp_path, None if temporary else NativeRoleThread())
    handshake = _native_handshake(tmp_path, ephemeral=temporary)
    _respond_to_session(session, 1, {})
    if moment == "write":
        _respond_to_session(session, 2, handshake)
        assert b"turn/start" in session.pending
    failure = TaskCancelledError if cancelled else MonitoringInterruptedError
    child = Mock()
    child.poll.return_value = None
    child.stdout.read.return_value = None
    with (
        patch.object(swe_driver, "is_request_tracked", return_value=cancelled),
        patch.object(swe_driver, "check_cancellation", side_effect=TaskCancelledError) as check,
        patch("workbench.models.swe_driver.os.set_blocking"),
        pytest.raises(failure),
    ):
        if moment == "handshake":
            _respond_to_session(session, 2, handshake)
        else:
            swe_driver._exchange(child, session, 3, 3)
    if moment == "handshake":
        assert b"turn/start" not in session.pending
    child.stdin.write.assert_not_called()
    if cancelled:
        check.assert_called_once_with(session.request_id, in_flight=True)


@pytest.mark.parametrize("standard_tools", (False, True))
def test_workbench_temporary_role_rechecks_cancellation_after_answer(
    tmp_path: Path, standard_tools: bool
) -> None:
    pending = codex_process.CodexCall(
        settings=DevelopmentSettings(),
        request_id="a" * 32,
        root=tmp_path,
        role=Role.BACKEND_DEVELOPER,
        phase="task",
        can_write=True,
        standard_tools=standard_tools,
        summarized=False,
        native_role=True,
    )

    def complete(command: list[str], **_kwargs: object) -> None:
        Path(command[command.index("--output-last-message") + 1]).write_text(
            "done", encoding="utf-8"
        )

    with (
        patch.object(codex_process, "is_request_tracked", return_value=True),
        patch.object(codex_process, "build_child_environment", return_value={}),
        patch.object(codex_process, "run_metered", side_effect=complete) as metered,
        patch.object(
            codex_process, "check_cancellation", side_effect=[None, TaskCancelledError]
        ) as cancel,
        pytest.raises(TaskCancelledError),
    ):
        pending.invoke(
            ["codex"],
            prompt="action",
            schema_text="",
            shared="",
            model="gpt-test",
            parts=None,
            metrics=None,
        )
    metered.assert_called_once()
    assert metered.call_args.kwargs["native_role"] is True
    assert metered.call_args.kwargs["role_thread"] is None
    assert metered.call_args.kwargs["standard_tools"] is standard_tools
    assert cancel.call_args_list == [
        call(pending.request_id),
        call(pending.request_id, in_flight=True),
    ]


def test_native_role_resume_blocks_over_budget_history_before_opening_process(
    tmp_path: Path,
) -> None:
    binding = NativeRoleThread(
        _NATIVE_THREAD_ID,
        "d" * 64,
        NativeThreadUsage(
            input_tokens=32_000, cached_input_tokens=0, output_tokens=1, context_tokens=32_000
        ),
    )
    pending = codex_process.CodexCall(
        settings=DevelopmentSettings(),
        request_id="a" * 32,
        root=tmp_path,
        role=Role.BACKEND_DEVELOPER,
        phase="repair",
        can_write=True,
        standard_tools=True,
        summarized=False,
        native_role=True,
    )
    with (
        patch.object(codex_process, "is_request_tracked", return_value=True),
        patch.object(codex_process, "run_metered") as launch,
        pytest.raises(MonitoringInterruptedError, match="超过预算"),
    ):
        pending.invoke(
            ["codex"],
            prompt="follow up",
            schema_text="",
            shared="",
            model=None,
            parts=None,
            metrics=None,
            role_thread=binding,
        )
    launch.assert_not_called()
    assert binding.confirmed_thread_id is None


def test_runtime_policy_may_select_a_model_but_cannot_override_low() -> None:
    with evaluation_workspace("gpt-test", runtime_policy=True) as root:
        with pytest.raises(ValueError, match="日常角色推理档位"):
            codex_command("codex", False, native_role=True)
        cmd = codex_command("codex", False)[1]
        assert "--model" not in cmd
        cmd.extend(["--model", "gpt-test", "-"])
        session = _Session(cmd, root, b"prompt", CodexEvents(None), TurnMeter())
        assert session.args.count('model_reasoning_effort="low"') == 1
        session.receive(b'{"id":1,"result":{}}')
        handshake = _handshake(root, False)
        session.receive(json.dumps(dict(id=2, result=handshake)).encode())
        assert json.loads(session.pending)["params"]["effort"] == "low"
        for effort in ("high", None):
            with pytest.raises(ValueError, match="推理档位"):
                _Session(
                    cmd, root, b"prompt", CodexEvents(None), TurnMeter(), evaluation_effort=effort
                )


def test_command_requires_exactly_one_low_effort_option() -> None:
    with evaluation_workspace("gpt-test") as root:
        cmd = codex_command("codex", False)[1]
        option = 'model_reasoning_effort="low"'
        index = cmd.index(option)
        for invalid in (
            [*cmd[: index - 1], *cmd[index + 1 :]],
            [*cmd[:index], 'model_reasoning_effort="high"', *cmd[index + 1 :]],
            [*cmd, "-c", option],
            [*cmd, "-c", 'model_reasoning_effort = "medium"'],
        ):
            with pytest.raises(ValueError, match="推理档位"):
                _Session([*invalid, "-"], root, b"prompt", CodexEvents(None), TurnMeter())


@pytest.mark.parametrize(
    ("evaluation", "native_role"), [(True, False), (False, False), (False, True)]
)
@pytest.mark.parametrize("effort", ["medium", "other", None, "missing"])
def test_unconfirmed_effort_blocks_turn(
    evaluation: bool, native_role: bool, effort: str | None
) -> None:
    root, cmd = codex_command("codex", False, native_role=native_role)
    role = Role.CODE_REVIEWER
    session = _Session(
        [*cmd, "--model", "gpt-test", "-"],
        root,
        b"prompt",
        CodexEvents(role),
        TurnMeter(role.value),
        standard_tools=True,
        evaluation=evaluation,
        native_role=native_role,
    )
    session.receive(b'{"id":1,"result":{}}')
    handshake = _handshake(root, False)
    if effort == "missing":
        del handshake["reasoningEffort"]
    else:
        opposite_effort = "low" if native_role else "high"
        handshake["reasoningEffort"] = opposite_effort if effort == "other" else effort
    expected_effort = "high" if native_role else "low"
    with pytest.raises(ValueError, match=f"推理档位为 {expected_effort}$"):
        session.receive(json.dumps(dict(id=2, result=handshake)).encode())
    assert b"turn/start" not in session.pending


def test_only_skill_path_compression_can_be_enabled() -> None:
    with evaluation_workspace("gpt-test") as root:
        cmd = codex_command("codex", False)[1]
        assert "--enable" not in cmd
        for feature in ("compress_skill_paths", "plugins"):
            args = [*cmd, "--enable", feature, "-"]
            if feature == "plugins":
                with pytest.raises(ValueError, match="不支持的 SWE 参数"):
                    _Session(args, root, b"prompt", CodexEvents(None), TurnMeter())
            else:
                session = _Session(args, root, b"prompt", CodexEvents(None), TurnMeter())
                assert session.args[-2:] == ["--enable", feature]


def _session(root: Path, write: bool = False) -> _Session:
    cmd = codex_command("codex", write)[1]
    session = _Session([*cmd, "-"], root, b"prompt", CodexEvents(None), TurnMeter())
    session.receive(b'{"id":1,"result":{}}')
    return session


@pytest.mark.parametrize(
    "fault",
    [
        "parent",
        "root_turn",
        "turn",
        "failed",
        "late",
        "missing",
        "usage",
        "extra",
        "rerouted",
        "error",
        "duplicate",
        "merged",
        "pending",
        "unclosed",
    ],
)
def test_native_rejects_incomplete_or_unrelated_work(fault: str) -> None:
    with measure_trial():
        meter = start_meter("direct")
        usage = NativeUsage(meter)
        tokens = dict(inputTokens=10, cachedInputTokens=2, outputTokens=3)
        meter.observe("thread/tokenUsage/updated", dict(tokenUsage=dict(total=tokens, last=tokens)))

        def emit(method: str, **params: Any) -> None:
            usage.observe(method, dict(threadId=key, **params), "main", "root")

        with pytest.raises(ValueError, match="原生"):
            for key in ("a", "b", "c")[: 3 if fault == "extra" else 1 if fault == "missing" else 2]:
                turn = dict(id=key, rootTurnId="foreign" if fault == "root_turn" else "root")
                emit(
                    "thread/started",
                    thread=dict(id=key, parentThreadId="other" if fault == "parent" else "main"),
                )
                emit("turn/started", turn=turn)
                if fault == "duplicate":
                    emit("turn/started", turn=turn)
                if fault in ("rerouted", "error"):
                    emit(
                        "model/rerouted" if fault == "rerouted" else "error",
                        turnId=key,
                        willRetry=False,
                    )
                last = dict(tokens, outputTokens=2) if fault == "merged" else tokens
                if fault == "unclosed":
                    emit("item/started", turnId=key, item=dict(id="tool", type="commandExecution"))
                if fault != "usage":
                    emit(
                        "thread/tokenUsage/updated",
                        turnId="bad" if fault == "turn" else key,
                        tokenUsage=dict(total=tokens, last=last),
                    )
                if fault == "pending":
                    emit("item/started", turnId=key, item=dict(id="tool", type="commandExecution"))
                emit(
                    "turn/completed",
                    turn=dict(turn, status="failed" if fault == "failed" else "completed"),
                )
                if fault == "late":
                    emit(
                        "thread/tokenUsage/updated",
                        turnId=key,
                        tokenUsage=dict(total=tokens, last=tokens),
                    )
            usage.finish(dict(input_tokens=10, cached_input_tokens=2, output_tokens=3))


_DYNAMIC_SERVER = """
import json,sys
def rpc(method):
    msg=json.loads(sys.stdin.readline())
    assert msg["method"]==method
    return msg
def send(**data):
    print(json.dumps(data),flush=True)
rpc("initialize")
send(id=1,result={})
rpc("initialized")
thread=rpc("thread/start")["params"]
assert "model" not in thread and thread["permissions"]==":workspace"
group,=thread["dynamicTools"]
assert group["name"]=="jobpilot"
assert {"read_batch","search_code","run_lint"} <= {t["name"] for t in group["tools"]}
assert {t["name"] for t in group["tools"] if t.get("deferLoading")} == {
    "git_diff","check_diff","run_tests","run_lint","type_check","verify_python","find_references"}
send(id=2,result=json.loads(sys.argv[1]))
assert rpc("turn/start")["params"]["effort"] == "low"
send(id=3,result={"turn":{"id":"r"}})
def notify(method,**data):
    send(method=method,params=dict(threadId="t",turnId="r",**data))
notify("turn/started",turn={"id":"r"})
search=dict(namespace="jobpilot",tool="search_code",arguments={"query":"private"})
read=dict(namespace="jobpilot",tool="read_batch",arguments={"items":["private.py"]})
verify=dict(namespace="jobpilot",tool="run_lint",arguments={"path":"private.py"})
calls=[read, search, read, search, verify, search, read]
for i,call in enumerate(calls):
    notify("item/started",item=dict(type="dynamicToolCall",id=str(i),status="inProgress",**call))
    send(id=i,method="item/tool/call",params=dict(
        callId=str(i),threadId="t",turnId="r",supportedResultFormat="structuredContent",**call))
for i in range(len(calls)):
    msg=json.loads(sys.stdin.readline())
    assert msg["id"]==i and msg["result"]["success"]==(i!=3)
    text=msg["result"]["contentItems"][0]["text"]
    if i==3: assert json.loads(text)["error"]=="invalid_arguments"
    else: assert text==calls[i]["tool"]*1000
for i in reversed(range(len(calls))):
    notify("item/completed",item=dict(type="dynamicToolCall",id=str(i),
        status="failed" if i==3 else "completed",success=i!=3,**calls[i]))
notify("thread/tokenUsage/updated",tokenUsage={"total":{
    "inputTokens":40,"cachedInputTokens":0,"outputTokens":3}})
notify("turn/completed",turn={"id":"r","status":"completed"})
assert not sys.stdin.read()
"""


def test_workbench_protocol_batches_reads_separately_before_and_after_verification() -> None:
    root, command = codex_command("codex", True)
    handshake = _handshake(root)
    spawn = subprocess.Popen
    role = Role.BACKEND_DEVELOPER
    meter = TurnMeter(role.value)
    tools = Mock()
    with (
        patch("workbench.logger.codex_events.log_event") as log,
        patch("workbench.models.swe_driver.subprocess.Popen") as popen,
        patch("workbench.tools.agent_tools.call_tool", tools.verify),
        patch("workbench.tools.agent_tools.call_read_batch", tools.batch),
        patch("workbench.models.swe_driver.is_request_tracked", return_value=True),
    ):
        popen.side_effect = lambda argv, **kw: spawn(
            # 与实际 CLI 一样按 UTF-8 解码工具契约，不能依赖 Windows 默认代码页。
            [sys.executable, "-X", "utf8", "-u", "-c", _DYNAMIC_SERVER, json.dumps(handshake)],
            **kw,
        )
        tools.verify.side_effect = lambda *a, **kw: dict(
            success=True, contentItems=[dict(type="inputText", text=a[3] * 1000)]
        )
        tools.batch.side_effect = lambda *a: [
            agent_tools._result(error="invalid_arguments")
            if i == 3
            else dict(success=True, contentItems=[dict(type="inputText", text=name * 1000)])
            for i, (name, _) in enumerate(a[2])
        ]
        run_metered(
            [*command, "-"],
            prompt=b"workbench",
            cwd=root,
            env={},
            events=CodexEvents(role),
            warning_seconds=8,
            timeout=10,
            meter=meter,
            standard_tools=True,
            evaluation=False,
        )
        read = ("read_batch", {"items": ["private.py"]})
        search = ("search_code", {"query": "private"})
        assert tools.mock_calls == [
            call.batch("codex", root, [read, search, read, search]),
            call.verify("codex", root, True, "run_lint", {"path": "private.py"}, guard=ANY),
            call.batch("codex", root, [search, read]),
        ]
        assert meter.tool_counts and meter.tool_counts["total"] == 7
        assert [tool.status for tool in meter.response_tools[0]].count("failed") == 1
        assert "private.py" not in str(log.call_args_list)
        assert "read_batch" * 2 not in str(log.call_args_list)


def _dynamic_call(session: _Session, rpc_id: int = 0, **kv: object) -> None:
    params: dict[str, object] = dict(
        namespace="jobpilot",
        tool="search_code",
        arguments={"query": "private"},
        threadId="t",
        turnId="r",
        callId="a",
    )
    params.update(kv)
    session.receive(json.dumps(dict(id=rpc_id, method="item/tool/call", params=params)).encode())


def test_fork_binds_source_and_role_before_tool_dispatch(tmp_path: Path) -> None:
    role = Role.CODE_REVIEWER
    with (
        evaluation_workspace("gpt-test") as root,
        patch.object(agent_tools, "call_read_batch") as batch,
        patch.object(swe_driver, "is_request_tracked", return_value=True),
        swe_driver.fork_session(),
    ):
        command = [*codex_command("codex", False)[1], "-"]
        session = _Session(
            command,
            root,
            b"commonprivate",
            CodexEvents(role),
            TurnMeter(role.value),
            "common",
            standard_tools=True,
        )
        session.request_id = "1" * 32
        with pytest.raises(ValueError, match="只读规划"):
            swe_driver.prepare_fork(session, 1, 2)
        source = swe_driver._SOURCE.get()
        assert source is not None
        source.identity = (session.request_id, root, "gpt-test", "common")
        source.history = source.home / "sample.jsonl"
        source.history.write_bytes(b"sample")
        source.thread_id = "parent"
        with pytest.raises(ValueError, match="公共历史已变化"):
            swe_driver.prepare_fork(session, 1, 2)
        source.digest = sha256(b"sample").digest()
        session.request_id = "2" * 32
        with pytest.raises(ValueError, match="分叉请求"):
            swe_driver.prepare_fork(session, 1, 2)
        session.request_id = "1" * 32
        swe_driver.prepare_fork(session, 1, 2)
        session.receive(b'{"id":1,"result":{}}')
        assert json.loads(session.pending.splitlines()[-1])["method"] == "thread/fork"
        assert b"dynamicTools" not in session.pending
        handshake = _handshake(root, False)
        thread = dict(ephemeral=True, id="t", forkedFromId="parent", path=None)
        for change in (dict(id="parent"), dict(forkedFromId="other"), dict(path=str(tmp_path))):
            handshake["thread"] = thread | change
            with pytest.raises(ValueError, match="分叉来源"):
                session.receive(json.dumps(dict(id=2, result=handshake)).encode())
        handshake["thread"] = thread
        session.receive(json.dumps(dict(id=2, result=handshake)).encode())
        assert json.loads(session.pending)["params"]["effort"] == "low"
        assert json.loads(session.pending)["params"]["input"][0]["text"] == "private"
        session.receive(b'{"id":3,"result":{"turn":{"id":"r"}}}')
        args = dict(action="git_diff", args=dict(include_status=True))
        item: dict[str, object] = dict(
            type="dynamicToolCall", namespace="jobpilot", id="a", tool="role_action", arguments=args
        )
        params = dict(threadId="t", turnId="r", item=item)
        session.receive(json.dumps(dict(method="item/started", params=params)).encode())
        with pytest.raises(ValueError, match="未授权"):
            _dynamic_call(session, tool="role_action", arguments=dict(action="run_tests", args={}))
        batch.assert_not_called()
        _dynamic_call(session, tool="role_action", arguments=args)
        batch.return_value = [dict(success=True, contentItems=[])]
        session.flush_reads()
        batch.assert_called_once_with("codex", root, [("git_diff", args["args"])])
        item.update(status="completed", success=True)
        session.receive(json.dumps(dict(method="item/completed", params=params)).encode())
        assert not session.active_calls
    assert not swe_driver.fork_enabled()


def test_dynamic_tools_bind_item_to_call_identity_permission_and_stage() -> None:
    with (
        evaluation_workspace("gpt-test") as root,
        patch("workbench.tools.agent_tools.call_read_batch") as batch,
        patch("workbench.models.swe_driver.is_request_tracked", return_value=True) as tracked,
    ):
        command = [*codex_command("codex", False)[1], "-"]
        role = Role.CODE_REVIEWER
        session = _Session(
            command, root, b"prompt", CodexEvents(role), TurnMeter(role.value), standard_tools=True
        )
        with pytest.raises(ValueError):
            _dynamic_call(session)
        session.receive(b'{"id":1,"result":{}}')
        assert b"search_code" in session.pending and b"run_tests" not in session.pending
        session.receive(json.dumps(dict(id=2, result=_handshake(root, False))).encode())
        assert json.loads(session.pending)["params"]["effort"] == "low"
        session.receive(b'{"id":3,"result":{"turn":{"id":"r"}}}')

        def notify(method: str, **data: object) -> None:
            params = dict(threadId="t", turnId="r", **data)
            session.receive(json.dumps(dict(method=method, params=params)).encode())

        with pytest.raises(ValueError):
            _dynamic_call(session)
        item = dict(
            type="dynamicToolCall",
            namespace="jobpilot",
            id="a",
            tool="search_code",
            arguments={"query": "private"},
        )
        with pytest.raises(ValueError):
            notify("item/started", item=dict(item, tool="run_tests"))
        notify("item/started", item=item)
        for change in (
            {"threadId": "other"},
            {"turnId": "other"},
            {"callId": "unknown"},
            {"tool": "run_tests"},
            {"namespace": "other"},
            {"arguments": {"path": "other.py"}},
        ):
            with pytest.raises(ValueError):
                _dynamic_call(session, **change)
        with pytest.raises(ValueError):
            session.receive(b'{"id":0,"method":"unknown","params":{}}')
        batch.assert_not_called()
        batch.return_value = [agent_tools._result(error="invalid_arguments")]
        _dynamic_call(session)
        with pytest.raises(ValueError):
            _dynamic_call(session)
        with pytest.raises(ValueError, match="回执不匹配"):
            notify("item/completed", item=dict(item, status="failed", success=False))
        session.flush_reads()
        with pytest.raises(ValueError):
            notify("turn/completed", turn=dict(id="r", status="completed"))
        notify("item/completed", item=dict(item, status="failed", success=False))
        with pytest.raises(ValueError):
            notify("item/started", item=item)
        tracked.return_value = False
        notify("item/started", item=dict(item, id="b"))
        params = dict(
            threadId="t",
            turnId="r",
            callId="b",
            namespace="jobpilot",
            tool="search_code",
            arguments=item["arguments"],
        )
        with pytest.raises(MonitoringInterruptedError):
            session.receive(json.dumps(dict(id=1, method="item/tool/call", params=params)).encode())
        batch.assert_called_once_with("codex", root, [("search_code", {"query": "private"})])


@pytest.mark.parametrize(
    "mode", ["limit", "truncated", "malformed", "interrupted", "lost_tracking", "timeout", "native"]
)
def test_read_batch_boundaries_and_no_replay(mode: str) -> None:
    with (
        evaluation_workspace("gpt-test") as root,
        patch("workbench.tools.agent_tools.call_read_batch") as batch,
        patch("workbench.models.swe_driver.is_request_tracked", return_value=True) as tracked,
    ):
        command = [*codex_command("codex", False)[1], "-"]
        session = _Session(
            command,
            root,
            b"prompt",
            CodexEvents(Role.CODE_REVIEWER),
            TurnMeter(),
            standard_tools=True,
        )
        session.receive(b'{"id":1,"result":{}}')
        session.receive(json.dumps(dict(id=2, result=_handshake(root, False))).encode())
        session.receive(b'{"id":3,"result":{"turn":{"id":"r"}}}')
        session.pending = b""
        count = 12 if mode == "limit" else 2
        batch.return_value = [dict(success=True, contentItems=[])] * count
        for i in range(count):
            item = dict(
                type="dynamicToolCall",
                namespace="jobpilot",
                id=str(i),
                tool="search_code",
                arguments={"query": "private"},
            )
            params = dict(threadId="t", turnId="r", item=item)
            session.receive(json.dumps(dict(method="item/started", params=params)).encode())
            _dynamic_call(session, rpc_id=i, callId=str(i))
            if i < count - 1:
                batch.assert_not_called()
        if mode == "interrupted":
            tracked.return_value = False
            with pytest.raises(MonitoringInterruptedError):
                session.flush_reads()
            batch.assert_not_called()
        elif mode == "timeout":
            session.timeout = 0
            with pytest.raises(subprocess.TimeoutExpired):
                session.flush_reads()
            batch.assert_not_called()
        elif mode == "lost_tracking":
            tracked.side_effect = [True, False]
            with pytest.raises(MonitoringInterruptedError):
                session.flush_reads()
            session.flush_reads()
            assert batch.call_count == 1 and not session.pending
        elif mode in ("truncated", "malformed"):
            if mode == "truncated":
                batch.return_value.pop()
            else:
                batch.return_value[-1] = dict(success="true", contentItems=[])
            with pytest.raises(ValueError, match="回执不完整"):
                session.flush_reads()
            session.flush_reads()
            assert batch.call_count == 1 and not session.pending
        else:
            if mode == "native":
                params["item"] = dict(type="fileChange", id="edit")
                session.receive(json.dumps(dict(method="item/started", params=params)).encode())
            assert [json.loads(line)["id"] for line in session.pending.splitlines()] == list(
                range(count)
            )
            session.flush_reads()
            assert batch.call_count == 1


def _reader(
    root: Path, role: Role, *, can_write: bool = False, evaluation: bool = True
) -> _Session:
    command = [*codex_command("codex", can_write)[1], "-"]
    session = _Session(
        command,
        root,
        b"prompt",
        CodexEvents(role),
        TurnMeter(role.value),
        standard_tools=True,
        evaluation=evaluation,
    )
    _start_reader(session, can_write)
    return session


def _start_reader(session: _Session, can_write: bool) -> None:
    session.receive(b'{"id":1,"result":{}}')
    session.receive(json.dumps(dict(id=2, result=_handshake(session.cwd, can_write))).encode())
    session.receive(b'{"id":3,"result":{"turn":{"id":"r"}}}')
    session.pending = b""


def _read_once(session: _Session, path: str = "sample.py", **overrides: object) -> dict[str, Any]:
    return _invoke_once(session, "read_batch", {"items": [path]}, **overrides)


def _queue_tool(
    session: _Session, name: str, arguments: dict[str, object]
) -> tuple[int, dict[str, Any]]:
    index = len(session.requests)
    call_id = f"tool-{index}"
    args = dict(tool=name, arguments=arguments)
    item: dict[str, Any] = dict(type="dynamicToolCall", namespace="jobpilot", id=call_id, **args)
    params = dict(threadId="t", turnId="r", item=item)
    session.receive(json.dumps(dict(method="item/started", params=params)).encode())
    _dynamic_call(session, rpc_id=index, callId=call_id, **args)
    return index, params


def _invoke_once(
    session: _Session, name: str, arguments: dict[str, object], **overrides: object
) -> dict[str, Any]:
    index, params = _queue_tool(session, name, arguments)
    session.flush_reads()
    response = json.loads(session.pending)
    assert response["id"] == index
    session.pending = b""
    result: dict[str, Any] = response["result"]
    item = params["item"]
    item.update(result, status="completed")
    item.update(overrides)
    session.receive(json.dumps(dict(method="item/completed", params=params)).encode())
    return result


@pytest.mark.parametrize("name", ["run_tests", "verify_python", "read_batch"])
@pytest.mark.parametrize("mode", ["provide", "tamper", "off", "withdrawn"])
def test_failure_lookup_is_bound_to_original_reply(name: str, mode: str) -> None:
    from contextlib import nullcontext

    request = "a" * 32
    reading = name == "read_batch"
    original: dict[str, Any] = (
        agent_tools._result(error="invalid_arguments")
        if reading
        else agent_tools._result("1 failed", "check_failed", 1)
    )
    args: dict[str, object] = {"items": []} if reading else {"path": "tests/test_sample.py"}
    if name == "verify_python":
        args = {"path": "sample.py", "tests": "tests/test_sample.py"}
    entries = list(sources._procedures(Counter({"K11": 1, "K12": 1}), Counter()))
    with (
        patch.object(swe_driver, "is_request_tracked", return_value=True),
        patch.object(runtime, "is_request_tracked", return_value=True),
        patch.object(capture_session, "current", return_value=Mock(request_id=request)),
        patch.object(
            sources, "catalog", return_value=([] if mode == "withdrawn" else entries, 0)
        ) as read,
        patch.object(usage, "record") as record,
        patch.object(agent_tools, "call_tool", return_value=original),
        patch.object(agent_tools, "call_read_batch", return_value=[original]),
        runtime.development_knowledge() if mode != "off" else nullcontext(),
        runtime.track_role(request, "b" * 32) as role,
    ):
        role.items = ()
        session = _reader(sources.ROOT, Role.BACKEND_DEVELOPER, can_write=True, evaluation=False)
        session.evidence = Mock()
        if mode == "tamper":
            with pytest.raises(ValueError, match="遇错参考"):
                _invoke_once(
                    session, name, args, status="failed", contentItems=original["contentItems"]
                )
            session.evidence.confirm.assert_not_called()
        else:
            reply = _invoke_once(session, name, args, status="failed")
            body = json.loads(reply["contentItems"][0]["text"])
            if mode == "provide":
                assert ("K12" if reading else "K11") in body.pop("reference")
            assert body == json.loads(original["contentItems"][0]["text"])
            confirmed = session.evidence.confirm.call_args.args[0]
            assert confirmed["contentItems"] == original["contentItems"]
            assert _invoke_once(session, name, args, status="failed") == original
        assert read.call_count == int(mode != "off")
    assert record.call_args_list[0].kwargs["trigger"] == "start"
    if mode == "off":
        assert record.call_count == 1
    else:
        assert record.call_count == 2 and record.call_args.kwargs["trigger"] == "failure"
        assert record.call_args.kwargs["provided"] is (mode == "provide")


@pytest.mark.parametrize("name", ["search_code", "inspect_code"])
def test_search_delivery_rechecks_original_on_repeat_and_after_edit(name: str) -> None:
    with (
        evaluation_workspace("gpt-test") as root,
        tool_cache.tool_session(),
        read_session(),
        patch.object(swe_driver, "is_request_tracked", return_value=True),
        patch.object(agent_tools, "_sandbox", side_effect=lambda _, *a: agent_tools._run_jobs(*a)),
        patch.object(search_delivery, "select_candidates", return_value=(2,)) as select,
        patch.object(swe_driver, "log_event") as events,
    ):
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        folder = root / "workbench/tools"
        folder.mkdir(parents=True)
        other = folder / "billing.py"
        other.write_text("lookup('other_source', some_long_argument)\n" * 60, encoding="utf8")
        (folder / "orders.py").write_text("lookup('target_source')\n", encoding="utf8")
        args: dict[str, object] = {"query": "lookup", "path": "workbench/tools"}
        if name == "inspect_code":
            args["items"] = ["workbench/tools/billing.py:1-2"]
        reader = _reader(root, Role.BACKEND_DEVELOPER, evaluation=False)
        task = "定位订单查询调用方"
        with retrieval_session(task, "gemma_code"):
            before = _invoke_once(reader, name, args)
            select.assert_not_called()  # 未跟踪
        subprocess.run(["git", "add", "workbench"], cwd=root, check=True)
        with retrieval_session(task, "static"):
            assert _invoke_once(reader, name, args) == before
        with retrieval_session(
            task, "gemma_code", GemmaStages.all_enabled().model_copy(update={"c": False})
        ):
            assert _invoke_once(reader, name, args) == before
            select.assert_not_called()
        with retrieval_session(
            task, "gemma_code", GemmaStages.all_disabled().model_copy(update={"c": True})
        ):
            for role in (Role.TEST_ENGINEER, Role.CODE_REVIEWER):
                assert _invoke_once(_reader(root, role, evaluation=False), name, args) == before
            assert _invoke_once(_reader(root, Role.PROJECT_MANAGER), name, args) == before
            select.assert_not_called()
            first = decode_reply(name, _invoke_once(reader, name, args))
            assert first.truncated and first.gaps and first.gaps[0].reason == "search"
            assert first.next_reads is None and "相同参数" in first.text
            assert "billing.py 命中 L1,L2" in first.text and "L60" in first.text
            assert "orders.py:1: lookup('target_source')" in first.text
            assert "other_source" not in first.text.partition("\n[2 ok]\n")[0]
            if name == "inspect_code":
                tail = decode_reply(name, before).text.partition("\n[2 ok]\n")[2]
                assert "other_source" in tail and first.text.endswith("\n[2 ok]\n" + tail)
            assert _invoke_once(reader, name, args) == before
            other.write_text("lookup('changed')\n", encoding="utf8")
            after = decode_reply(name, _invoke_once(reader, name, args))
            assert "changed" in after.text and "other_source" not in after.text
            counts = tool_cache.read_counts()
            assert counts is not None and counts[0] >= 2
            select.assert_called_once()
            assert select.call_args.args[0] == task
            assert "lookup" not in str(select.call_args) and "_source" not in str(select.call_args)
            usage = [c for c in events.call_args_list if c.args[0].startswith("retrieval.")]
            assert [c.args[0] for c in usage] == ["retrieval.delivered", "retrieval.reread"]
            assert usage[0].kwargs["before_tokens"] == usage[1].kwargs["after_tokens"]
            assert 0 < usage[0].kwargs["after_tokens"] < usage[0].kwargs["before_tokens"]
            assert "lookup" not in str(usage)


def test_only_model_issued_reads_record_host_results_without_source() -> None:
    with (
        evaluation_workspace("gpt-test") as root,
        patch.object(swe_driver, "is_request_tracked", return_value=True),
        measure_read_requests() as reads,
        patch.object(agent_tools, "call_read_batch") as batch,
    ):
        role = Role.CODE_REVIEWER
        session = _reader(root, role)
        items = [
            "workbench/tools/billing.py",
            "README.md#SecretTitle",
            "tests/test_billing.py:2-3",
            "workbench/tools/billing.py:Invoice@9",
        ]
        mixed = agent_tools._result("[1 ok]\n[2 error=invalid_path]", name="inspect_code")
        batch.return_value = [mixed]
        assert _invoke_once(session, "inspect_code", {"query": "hidden", "items": items}) == mixed
        refused = agent_tools._result("private", "invalid_arguments", name="read_batch")
        batch.return_value = [refused]
        rejected: list[dict[str, object]] = [{}, {"items": [None]}, {"items": ["../unsafe.py"]}]
        for args in rejected:
            assert _invoke_once(session, "read_batch", args) == refused
        batch.return_value = [
            agent_tools._result("… [truncated]", "out_of_range", name="read_batch")
        ]
        assert not _read_once(session, "@more-0000000000000000")["success"]
        # 直接由宿主读取资料不经过模型的工具入口。
        agent_tools.call_read_batch("codex", root, [("read_batch", {"items": items})])
        batch.return_value = [agent_tools._result("", name="read_batch")]
        with measure_read_requests() as other:
            _read_once(_reader(root, Role.TEST_ENGINEER), "tests/test_one.py")
            assert other.snapshot()[Role.TEST_ENGINEER].empty == 1
        assert current_read_requests() is reads
        snapshot = reads.snapshot()
        assert list(snapshot) == [role]
        profile = snapshot[role]
        assert profile.tools == {"inspect_code": 1, "read_batch": 4}
        assert profile.errors == {"invalid_arguments": 3, "out_of_range": 1}
        assert profile.gaps == {"unknown": 1} and profile.truncated == 1
        assert profile.selectors == {
            "file": 1,
            "heading": 1,
            "symbol": 1,
            "lines": 1,
            "unknown": 3,
            "continuation": 1,
        }
        assert profile.sources == {"source": 2, "test": 1, "document": 1, "unknown": 4}
        raw = profile.model_dump_json()
        assert not any(s in raw for s in ("more-", "billing", "private", "SecretTitle", "Invoice"))
    assert current_read_requests() is None


def _long_search_result() -> dict[str, object]:
    text = "workbench/tools/a.py:1: lookup()\nworkbench/tools/b.py:1: lookup()" + "z" * 2800
    return agent_tools._result(text, name="search_code")


@pytest.mark.parametrize("mode", ["fixed", "runtime", "mismatch"])
def test_only_runtime_workspace_filters_search_results(mode: str, tmp_path: Path) -> None:
    name = "search_code"
    args: dict[str, object] = {"query": "lookup"}
    original = _long_search_result()

    def exchange(_: object, session: _Session, *args_unused: object) -> None:
        assert session.evaluation
        _start_reader(session, False)
        first = _invoke_once(session, name, args)
        if mode == "runtime":
            assert decode_reply(name, first).truncated
        else:
            assert first == original
        assert _invoke_once(session, name, args) == original
        session.reply = "ok"

    with (
        evaluation_workspace("gpt-test", runtime_policy=mode != "fixed") as root,
        measure_trial(),
        measure_read_requests() as reads,
        retrieval_session("定位查询函数", "gemma_code"),
        patch.object(codex_process, "is_request_tracked", return_value=True),
        patch.object(swe_driver, "is_request_tracked", return_value=True),
        patch.object(swe_driver, "_open_child"),
        patch.object(swe_driver, "_finish"),
        patch.object(swe_driver, "_exchange", side_effect=exchange),
        patch.object(search_delivery, "has_public_paths", return_value=True),
        patch.object(search_delivery, "select_candidates", return_value=(1,)) as select,
        patch.object(agent_tools, "call_read_batch", side_effect=lambda *_: [original]),
        patch.object(swe_driver, "log_event") as log,
    ):
        command = codex_command("codex", False)[1]
        if mode != "fixed":
            command.extend(["--model", "gpt-test"])
        if mode == "mismatch":
            root = tmp_path
            command[command.index("--cd") + 1] = str(root)
        if mode == "runtime":
            # 仅处于运行策略副本中，未由宿主绑定筛选根目录的评测会话仍保留原回执。
            unbound = _Session(
                [*command, "-"],
                root,
                b"prompt",
                CodexEvents(Role.PROJECT_MANAGER),
                TurnMeter(),
                standard_tools=True,
            )
            _start_reader(unbound, False)
            assert _invoke_once(unbound, name, args) == original
            select.assert_not_called()
        caller = codex_process.CodexCall(
            DevelopmentSettings(standard_tools=True),
            "a" * 32,
            root,
            Role.PROJECT_MANAGER,
            phase="document",
            can_write=False,
            standard_tools=True,
            summarized=False,
        )
        assert (
            caller.invoke(
                command,
                prompt="定位查询函数",
                schema_text="",
                shared="",
                model="gpt-test",
                parts=None,
                metrics=None,
            )
            == "ok"
        )
        expected = ["retrieval.delivered", "retrieval.reread"] if mode == "runtime" else []
        assert [c.args[0] for c in log.call_args_list] == expected
        assert select.call_count == int(mode == "runtime")
        profile = reads.snapshot()[Role.PROJECT_MANAGER]
        assert profile.gaps == ({"search": 1} if mode == "runtime" else {})
        assert profile.tools == {"search_code": 3 if mode == "runtime" else 2}


@pytest.mark.parametrize("echo", [True, False])
def test_search_metrics_need_original_echo_before_new_query(echo: bool) -> None:
    name = "search_code"
    args: dict[str, object] = {"query": "lookup"}
    original = _long_search_result()
    with (
        evaluation_workspace("gpt-test") as root,
        retrieval_session("定位查询函数", "gemma_code"),
        patch.object(swe_driver, "is_request_tracked", return_value=True),
        patch.object(search_delivery, "has_public_paths", return_value=True),
        patch.object(search_delivery, "select_candidates", return_value=(1,)),
        patch.object(
            agent_tools,
            "call_read_batch",
            side_effect=lambda _, root, calls: [original] * len(calls),
        ),
        patch.object(swe_driver, "log_event") as log,
    ):
        session = _reader(root, Role.PROJECT_MANAGER, evaluation=False)
        pairs = [_queue_tool(session, name, args) for _ in range(2)]
        session.flush_reads()
        for (_, params), line in zip(pairs, session.pending.splitlines(), strict=True):
            item = params["item"]
            item.update(json.loads(line)["result"], status="completed")
            if not echo:
                item["contentItems"] = []
            session.receive(json.dumps(dict(method="item/completed", params=params)).encode())
        session.pending = b""
        assert log.call_count == int(echo)
        _invoke_once(session, name, args, contentItems=[])
        _invoke_once(session, name, {"query": "different"})
        assert log.call_count == int(echo)
        _invoke_once(session, name, args)
        _invoke_once(session, name, args)
        assert log.call_count == 2 * int(echo)


@pytest.mark.parametrize("mode", ["diff_first", "read_first", "separate", "swapped", "tester"])
def test_review_added_file_in_read_batch(mode: str) -> None:
    role = Role.TEST_ENGINEER if mode == "tester" else Role.CODE_REVIEWER
    with (
        evaluation_workspace("gpt-test") as root,
        request_context("a" * 32),
        collect_evidence(role) as stage,
        patch.object(swe_driver, "is_request_tracked", return_value=True),
        patch.object(
            agent_tools, "_sandbox", side_effect=lambda _, *a: agent_tools._run_jobs(*a)
        ) as sandbox,
    ):
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        path = "test_added.py"
        (root / path).write_text("def test_added(): pass\n", encoding="utf8")
        session = _reader(root, role)
        calls: list[tuple[str, dict[str, object]]] = [
            ("read_batch", {"items": [path]}),
            ("git_diff", {"include_status": True}),
        ]
        if mode == "diff_first":
            calls.reverse()
        if mode == "separate":
            assert _invoke_once(session, *calls.pop(0))["success"]
        queued = [_queue_tool(session, *entry) for entry in calls]
        session.flush_reads()
        assert sandbox.call_count == (2 if mode == "separate" else 1)
        replies = [json.loads(line) for line in session.pending.splitlines()]
        session.pending = b""
        assert [reply["id"] for reply in replies] == [index for index, _ in queued]
        for (name, _), reply in zip(calls, replies, strict=True):
            body = decode_reply(name, reply["result"])
            assert body.status == "ok" and not body.truncated
            assert ("def test_added()" if name == "read_batch" else f"?? {path}") in body.text
        # 逆序签收。仅错配正文时，原编号与参数仍合法，但证据必须失效。
        if mode == "swapped":
            replies.reverse()
        for (_, params), reply in zip(reversed(queued), reversed(replies), strict=True):
            params["item"].update(reply["result"], status="completed")
            session.receive(json.dumps(dict(method="item/completed", params=params)).encode())
        session.receive(
            b'{"method":"turn/completed","params":{"threadId":"t","turn":{"id":"r",'
            b'"status":"completed"}}}'
        )
        assert session.evidence is not None
        assert session.events.has_completed and not session.events.has_failed
        session.evidence.finish(session.recheck_review)
        assert sandbox.call_count == (1 if mode in ("swapped", "tester") else 2)
    proof = stage.snapshot()
    assert proof is not None
    assert proof.is_confirmed is (mode != "swapped")
    if mode in ("tester", "swapped"):
        assert proof.review_complete is None
    else:
        assert proof.diff_read and proof.review_complete is (mode != "separate")


@pytest.mark.parametrize("mode", ["complete", "stale", "evaluation", "tester"])
def test_review_host_expands_truncated_diff_for_the_same_tool_calls(mode: str) -> None:
    role = Role.TEST_ENGINEER if mode == "tester" else Role.CODE_REVIEWER
    upgraded = mode in {"complete", "stale"}
    with (
        evaluation_workspace("gpt-test") as root,
        request_context("a" * 32),
        collect_evidence(role) as stage,
        patch.object(swe_driver, "is_request_tracked", return_value=True),
        patch.object(agent_tools, "_sandbox", side_effect=lambda _, *a: agent_tools._run_jobs(*a)),
    ):

        def git(*args: str) -> None:
            subprocess.run(["git", *args], cwd=root, check=True)

        git("init", "-q")
        paths = [f"tests/test_bundle_{index}.py" for index in range(3)]
        (root / "tests").mkdir()
        for path in paths:
            (root / path).write_bytes(b"value = 'old'\n")
        git("add", "--", *paths)
        git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "base")
        for path in paths:
            (root / path).write_bytes(b"value = '" + b"x" * 1600 + b"'\n")

        session = _reader(root, role, evaluation=mode == "evaluation")
        args: dict[str, object] = {"include_status": True}
        queued = [_queue_tool(session, "git_diff", args) for _ in range(2)]
        with patch.object(
            agent_tools, "recheck_review_batch", wraps=agent_tools.recheck_review_batch
        ) as read:
            session.flush_reads()
        assert read.call_count == int(upgraded)
        if upgraded:
            assert read.call_args.args[-1] == (
                *(("git_diff", {"path": path}) for path in paths),
                ("git_status", {}),
            )
        replies = [json.loads(line) for line in session.pending.splitlines()]
        session.pending = b""
        for (index, params), reply in zip(queued, replies, strict=True):
            assert reply["id"] == index
            body = decode_reply("git_diff", reply["result"], allow_review_bundle=upgraded)
            assert body.truncated is not upgraded
            if upgraded:
                assert body.review_bundle is True
                assert all(f"diff --git a/{path} b/{path}\n" in body.text for path in paths)
                assert 4000 < len(body.text) <= 8000
            params["item"].update(reply["result"], status="completed")
            session.receive(json.dumps(dict(method="item/completed", params=params)).encode())
        if mode == "stale":
            # 状态仍同为已修改文件，正文变化仍不能沿用这份已签收的证据。
            (root / paths[-1]).write_bytes(b"value = 'stale'\n")
        assert session.evidence is not None
        session.evidence.finish(session.recheck_review)
    proof = stage.snapshot()
    assert proof is not None and proof.is_confirmed and proof.diff_read
    assert proof.review_complete is (None if mode == "tester" else mode == "complete")


@pytest.mark.parametrize("mode", ["read", "verify", "between", "unknown"])
def test_cancel_fences_dynamic_tools_without_finishing_the_turn(mode: str) -> None:
    task = task_store.TaskSession(
        task_store.DevelopmentTask(request_id="a" * 32, request=ChatRequest(text="模拟验证"))
    )
    task.save(status="unconfirmed")

    def cancel() -> None:
        task.apply_decision(task_store.DecisionRecord(action="cancel", expected_revision=1), None)

    def first_step(*args: object) -> dict[str, object]:
        cancel()
        if mode == "unknown":
            return agent_tools._result(error="timeout")
        return agent_tools._result("OK")

    with (
        evaluation_workspace("gpt-test") as root,
        patch.object(swe_driver, "is_request_tracked", return_value=True),
        patch.object(agent_tools, "call_read_batch") as batch,
        patch.object(agent_tools, "_run_check", side_effect=first_step) as checks,
    ):
        session = _reader(root, Role.BACKEND_DEVELOPER, can_write=True)
        if mode in ("read", "verify"):
            cancel()
        with pytest.raises(MonitoringInterruptedError if mode == "unknown" else TaskCancelledError):
            if mode == "read":
                _read_once(session)
            else:
                _invoke_once(
                    session, "verify_python", {"path": "sample.py", "tests": "tests/test_sample.py"}
                )
        batch.assert_not_called()
        assert checks.call_count == int(mode in ("between", "unknown"))
        assert not session.pending
        saved = task_store.read_task_snapshot(task.request_id)
        assert saved and saved.revision == 2 and saved.state.status == "cancel_requested"


def test_dynamic_guard_neither_creates_a_task_store_nor_ignores_store_failure(
    task_path: Path,
) -> None:
    with (
        evaluation_workspace("gpt-test") as root,
        patch.object(swe_driver, "is_request_tracked", return_value=True),
        patch.object(agent_tools, "call_read_batch", return_value=[agent_tools._result()]) as batch,
    ):
        session = _reader(root, Role.BACKEND_DEVELOPER)
        _read_once(session)
        assert not task_path.exists()
        task_path.write_bytes(b"invalid")
        with pytest.raises(TaskPersistenceError):
            _read_once(session)
        batch.assert_called_once()


@pytest.mark.parametrize("confirmed", [True, False])
def test_truncated_ticket_delivery_requires_an_exact_cli_echo(confirmed: bool) -> None:
    with (
        evaluation_workspace("gpt-test") as root,
        tool_cache.tool_session(),
        read_session() as reads,
        patch("workbench.models.swe_driver.is_request_tracked", return_value=True),
        patch.object(agent_tools, "_sandbox", side_effect=lambda _, *a: agent_tools._run_jobs(*a)),
    ):
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        (root / "sample.py").write_text("example = 1\n" * 1000, encoding="utf8")
        reader = _reader(root, Role.CODE_REVIEWER)
        result = _read_once(reader) if confirmed else _read_once(reader, contentItems=[])
        body = decode_reply("read_batch", result)
        assert body.next_reads and body.gaps
        count = reads.followup_counts()
        assert count and count.no_read == 1 and count.confirmed == int(confirmed)
        if confirmed:
            ticket = body.next_reads[0]
            _read_once(reader, f"{ticket.id}:{ticket.start}-{ticket.start + 1}")
            count = reads.followup_counts()
            assert count and count.resumed == 1 and count.confirmed == 2 and count.no_read == 1
            reads.confirm_delivery(body.next_reads)
            assert reads.followup_counts() == count
        assert not reader._ticket_replies


def test_mixed_batch_keeps_reused_text_and_refreshes_changed_files() -> None:
    with (
        evaluation_workspace("gpt-test") as root,
        tool_cache.tool_session(),
        patch("workbench.models.swe_driver.is_request_tracked", return_value=True),
        patch.object(agent_tools, "_sandbox", side_effect=lambda _, *a: agent_tools._run_jobs(*a)),
    ):
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        (root / "a.py").write_text("unchanged = 1\n" * 30, encoding="utf8")
        second = root / "b.py"
        second.write_text("version_one = 1\n" * 20, encoding="utf8")
        args: dict[str, object] = {"items": ["a.py", "b.py"]}
        reader = _reader(root, Role.CODE_REVIEWER)
        first = _invoke_once(reader, "read_batch", args)
        assert "unchanged" in str(first) and "version_one" in str(first)
        second.write_text("version_two = 2\n" * 20, encoding="utf8")
        full = _invoke_once(reader, "read_batch", args)
        assert "unchanged" in str(full) and "version_two" in str(full)
        assert "version_one" not in str(full)
        assert _invoke_once(reader, "read_batch", args) == full
        assert tool_cache.read_counts() == (1, 3)
        another = _reader(root, Role.TEST_ENGINEER)
        assert _invoke_once(another, "read_batch", args) == full


@pytest.mark.parametrize("barrier", ["missing_confirmation", "edit", "different_file_version"])
def test_reordered_batch_preserves_text_across_edits_and_missing_echo(barrier: str) -> None:
    with (
        evaluation_workspace("gpt-test") as root,
        tool_cache.tool_session(),
        patch("workbench.models.swe_driver.is_request_tracked", return_value=True),
        patch.object(agent_tools, "_sandbox", side_effect=lambda _, *a: agent_tools._run_jobs(*a)),
    ):
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        source = root / "a.py"
        old = "unchanged = 1\n" * 30
        source.write_text(old, encoding="utf8")
        (root / "b.py").write_text("extra = 2\n", encoding="utf8")
        reader = _reader(root, Role.BACKEND_DEVELOPER, can_write=True)
        if barrier == "missing_confirmation":
            _read_once(reader, "a.py:1-20", contentItems=[])
        else:
            _read_once(reader, "a.py:1-20")
            if barrier == "edit":
                params = dict(threadId="t", turnId="r", item=dict(type="fileChange", id="edit"))
                reader.receive(json.dumps(dict(method="item/started", params=params)).encode())
            else:
                source.write_text(old + "new_tail = 1\n", encoding="utf8")
        result = _invoke_once(reader, "read_batch", {"items": ["b.py", "a.py:1-20"]})
        assert "unchanged" in str(result) and "extra" in str(result)


def test_nonadjacent_cache_hits_keep_text_before_and_after_edit_or_check() -> None:
    with (
        evaluation_workspace("gpt-test") as root,
        tool_cache.tool_session(),
        patch("workbench.models.swe_driver.is_request_tracked", return_value=True),
        patch.object(agent_tools, "_sandbox", side_effect=lambda _, *a: agent_tools._run_jobs(*a)),
    ):
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        for path in ("sample.py", "other.py"):
            (root / path).write_text("same_text = 1\n" * 50, encoding="utf8")
        reader = _reader(root, Role.BACKEND_DEVELOPER, can_write=True)
        full = _read_once(reader)
        assert "same_text" in str(full)
        assert _read_once(reader, "other.py") == full
        assert _read_once(reader) == full
        assert _read_once(reader, "other.py") == full
        params = dict(threadId="t", turnId="r", item=dict(type="fileChange", id="edit"))
        reader.receive(json.dumps(dict(method="item/started", params=params)).encode())
        assert _read_once(reader) == full
        assert _read_once(reader, "other.py") == full
        with patch.object(agent_tools, "call_tool", return_value=agent_tools._result("passed")):
            _invoke_once(reader, "run_lint", {"path": "sample.py"})
        assert _read_once(reader) == full
        assert _read_once(reader, "other.py") == full


def test_cli_echo_keeps_full_cache_hits_with_fresh_sandbox_checks_and_metering() -> None:
    with (
        evaluation_workspace("gpt-test") as root,
        tool_cache.tool_session(),
        patch("workbench.models.swe_driver.is_request_tracked", return_value=True),
        patch.object(
            agent_tools, "_sandbox", side_effect=lambda _, *a: agent_tools._run_jobs(*a)
        ) as sandbox,
        patch.object(agent_tools, "log_event") as log,
    ):
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        source = root / "sample.py"
        source.write_text("original_value = 100\n" * 20, encoding="utf8")
        reader = _reader(root, Role.PROJECT_MANAGER)
        first = _read_once(reader)
        assert "original_value" in str(first)
        assert _read_once(reader) == first
        assert _read_once(reader) == first
        assert sandbox.call_count == 3
        total = dict(inputTokens=1000, cachedInputTokens=0, outputTokens=10)
        reader.meter.observe("thread/tokenUsage/updated", {"tokenUsage": {"total": total}})
        assert reader.meter.tool_counts == {"total": 3, "read": 3}
        assert [t.output_chars for t in reader.meter.response_tools[0]] == [
            len(first["contentItems"][0]["text"])
        ] * 3
        assert sum(c.args[0] == "retrieval.reused" for c in log.call_args_list) == 2
        assert "original_value" not in str(log.call_args_list)
        reviewer = _reader(root, Role.CODE_REVIEWER)
        assert _read_once(reviewer) == first
        (root / "new.py").touch()
        assert _read_once(reviewer) == first  # 无关文件不影响复核。
        source.write_text("modified_value = 100\n" * 20, encoding="utf8")
        assert "modified_value" in str(_read_once(reviewer))
        source.unlink()
        assert not _read_once(reviewer)["success"]


def test_unconfirmed_or_incomplete_reads_are_not_shortened() -> None:
    with (
        evaluation_workspace("gpt-test") as root,
        tool_cache.tool_session(),
        patch("workbench.models.swe_driver.is_request_tracked", return_value=True),
        patch.object(agent_tools, "_sandbox", side_effect=lambda _, *a: agent_tools._run_jobs(*a)),
    ):
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        source = root / "sample.py"
        reader = _reader(root, Role.CODE_REVIEWER)
        source.write_text("example = 1\n" * 20, encoding="utf8")
        first = _read_once(reader, contentItems=None)
        assert _read_once(reader, status="failed", success=False) == first
        assert _read_once(reader, contentItems=[{"type": "inputText", "text": "other"}]) == first
        assert _read_once(reader) == first
        params = dict(threadId="t", turnId="r", item=dict(type="commandExecution", id="shell"))
        reader.receive(json.dumps(dict(method="item/started", params=params)).encode())
        assert _read_once(reader) == first
        source.write_text("long_value = 1\n" * 600, encoding="utf8")
        long_read = _read_once(reader)
        assert json.loads(long_read["contentItems"][0]["text"])["truncated"]
        assert _read_once(reader) == long_read
        source.write_text("x = 1\n", encoding="utf8")
        assert _read_once(reader) == _read_once(reader)


def test_tool_specs_need_opt_in_and_a_permitted_role() -> None:
    root, command = codex_command("codex", True)
    role = Role.BACKEND_DEVELOPER
    for granted, enabled in ((None, True), (role, False)):
        session = _Session(
            [*command, "-"],
            root,
            b"p",
            CodexEvents(granted),
            TurnMeter(),
            standard_tools=enabled,
            evaluation=False,
        )
        session.receive(b'{"id":1,"result":{}}')
        assert b"dynamicTools" not in session.pending
        with pytest.raises(ValueError):
            result = dict(_handshake(root), model="")
            session.receive(json.dumps(dict(id=2, result=result)).encode())
    with pytest.raises(ValueError):
        _Session(
            [*command, "-"],
            root,
            b"p",
            CodexEvents(Role.PROJECT_MANAGER),
            TurnMeter(),
            standard_tools=True,
            evaluation=False,
        )


def test_inject_requires_acknowledgement_before_turn() -> None:
    with evaluation_workspace("gpt-test") as root:
        cmd = codex_command("codex", False)[1]
        session = _Session(
            [*cmd, "-"], root, b"rules-task", CodexEvents(None), TurnMeter(), "rules"
        )
        session.receive(b'{"id":1,"result":{}}')
        session.receive(json.dumps(dict(id=2, result=_handshake(root, False))).encode())
        assert json.loads(session.pending)["method"] == "thread/inject_items"
        assert b"task" not in session.pending
        with pytest.raises(ValueError):
            session.receive(b'{"id":4,"error":{"message":"bad"}}')
        assert b"turn/start" not in session.pending


@pytest.mark.parametrize("method", ["item/started", "item/completed", "thread/tokenUsage/updated"])
@pytest.mark.parametrize("turn", [{}, {"turnId": ""}, {"turnId": "previous"}])
def test_continuation_rejects_unattributed_events(method: str, turn: dict[str, str]) -> None:
    with evaluation_workspace("gpt-test") as root:
        session = _session(root)
        session.receive(json.dumps(dict(id=2, result=_handshake(root, False))).encode())
        session.receive(b'{"id":3,"result":{"turn":{"id":"current"}}}')
        session.previous_turn = "previous"
        params = dict(threadId="t", item=dict(type="agentMessage", text="unattributed"), **turn)
        with pytest.raises(ValueError, match="轮次不匹配"):
            session.receive(json.dumps(dict(method=method, params=params)).encode())
        assert not session.reply and not session.meter.samples


_PLANNING_SERVER = """
import json,sys
def rpc(method):
    msg=json.loads(sys.stdin.readline())
    assert msg["method"]==method
    return msg
def send(**data):
    print(json.dumps(data),flush=True)
rpc("initialize")
send(id=1,result={})
rpc("initialized")
assert rpc("thread/start")["params"]["permissions"]==":read-only"
send(id=2,result=json.loads(sys.argv[1]))
inject=rpc("thread/inject_items")
assert inject["params"]=={"threadId":"t","items":[{"type":"message","role":"user",
    "content":[{"type":"input_text","text":sys.argv[2]}]}]}
send(id=inject["id"],result={})
for index, phase in enumerate(sys.argv[3:]):
    turn=rpc("turn/start")
    params=turn["params"]
    assert params["threadId"]=="t" and params["input"][0]["text"]==phase
    assert params["outputSchema"]=={"title":phase}
    tid="r"+str(index)
    send(id=turn["id"],result={"turn":{"id":tid}})
    def notify(method,**kw):
        send(method=method,params=dict(threadId="t",turnId=tid,**kw))
    notify("turn/started",turn={"id":tid})
    delta=dict(inputTokens=100,cachedInputTokens=10,cacheWriteInputTokens=3,outputTokens=4)
    total={k:v*(index+1) for k,v in delta.items()}
    notify("thread/tokenUsage/updated",tokenUsage=dict(total=total,last=delta))
    notify("item/completed",item=dict(type="agentMessage",text=phase+" done"))
    notify("turn/completed",turn={"id":tid,"status":"completed"})
assert not sys.stdin.read()
"""


@pytest.mark.parametrize("change", ["none", "budget", "request", "rules", "role", "pause"])
def test_planning_reuses_only_matching_read_only_session(tmp_path: Path, change: str) -> None:
    spawn = subprocess.Popen
    children: list[subprocess.Popen[bytes]] = []
    manager = Role.PROJECT_MANAGER
    commands = [["document", "breakdown"]] if change == "none" else [["document"], ["breakdown"]]
    shared = "private rules"
    with (
        patch("workbench.logger.codex_events.log_event") as log,
        patch("workbench.models.swe_driver.subprocess.Popen") as popen,
        evaluation_workspace("gpt-test") as root,
    ):
        for i, phase in enumerate(["document", "breakdown"]):
            if i and change == "pause":
                break
            if i and change == "rules":
                shared = "changed rules"
            role = Role.CODE_REVIEWER if i and change == "role" else manager
            data = [
                sys.executable,
                "-u",
                "-c",
                _PLANNING_SERVER,
                json.dumps(_handshake(root, False)),
                shared,
            ]

            def launch(
                args: list[str], *, program: list[str] = data, **kw: Any
            ) -> subprocess.Popen[bytes]:
                child = spawn([*program, *commands[len(children)]], **kw)
                children.append(child)
                return child

            popen.side_effect = launch
            path = tmp_path / phase
            schema = tmp_path / (phase + ".json")
            schema.write_text(json.dumps(dict(title=phase)))
            command = codex_command("codex", False)[1]
            command.extend(
                ["--output-last-message", str(path), "--output-schema", str(schema), "-"]
            )
            step = PlanningStep(
                "other" if change == "request" and i else "test",
                phase,
                100,
                203 if change == "budget" else 204,
            )
            meter = TurnMeter(role.value)
            run_metered(
                command,
                cwd=root,
                env={},
                events=CodexEvents(role),
                prompt=(shared + phase).encode(),
                shared=shared,
                warning_seconds=8,
                timeout=10,
                meter=meter,
                planning=step if role is manager else None,
            )
            assert path.read_text() == phase + " done"
            assert meter.is_complete and len(meter.samples) == 1
            assert meter.samples[0].input_tokens == 100 and meter.cache_write_input_tokens == 3
            assert log.call_args.kwargs["input_tokens"] == 100
            assert log.call_args.kwargs["cache_write_input_tokens"] == 3
        assert popen.call_count == (1 if change in ("none", "pause") else 2)
        assert "private rules" not in str(log.call_args_list)
    assert all(child.returncode == 0 for child in children)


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


def test_terminal_activity_only_for_current_turn_without_stdin() -> None:
    with evaluation_workspace("gpt-test") as root:
        session = _session(root)
        session.receive(json.dumps(dict(id=2, result=_handshake(root, False))).encode())
        session.receive(b'{"id":3,"result":{"turn":{"id":"ok"}}}')
        method = "item/commandExecution/terminalInteraction"

        def notify(thread: str, turn: str) -> None:
            params = dict(threadId=thread, turnId=turn, itemId="i", processId="p", stdin="private")
            session.receive(json.dumps(dict(method=method, params=params)).encode())

        with (
            patch.object(session.meter, "observe", wraps=session.meter.observe) as observe,
            patch.object(session.events, "handle_line") as log,
        ):
            notify("unrelated", "ok")
            notify("t", "")
            with pytest.raises(ValueError, match="轮次不匹配"):
                notify("t", "old")
            notify("t", "ok")
            observe.assert_called_once_with(method, {})
            log.assert_not_called()
        assert not session.meter.samples and not session.items and not session.reply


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
        with patch("workbench.logger.codex_events.log_event") as log:
            notify("turn/completed", turn={"id": "ok", "status": "completed"})
            assert "input_tokens" not in log.call_args.kwargs
        assert session.usage == {} and not session.meter.is_complete


@pytest.mark.parametrize("mode", ["ordinary", "malformed_last", "mismatched_totals", "evaluation"])
def test_first_response_usage_is_written_only_for_reliable_daily_turns(
    tmp_path: Path, mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    role = Role.PROJECT_MANAGER
    root = tmp_path.resolve()
    monkeypatch.setattr("workbench.models.codex_workspace._PROJECT_ROOT", root)
    evaluation = mode == "evaluation"

    def notify(method: str, **values: object) -> None:
        params = dict(threadId="t", turnId="r", **values)
        session.receive(json.dumps(dict(method=method, params=params)).encode())

    configure_llm_logging(DevelopmentLogSettings(directory=tmp_path))
    try:
        with (
            evaluation_workspace("gpt-test") if evaluation else nullcontext(root) as workspace,
            request_context("a" * 32) as request,
            agent_call_context(request, role) as agent,
        ):
            session = _reader(workspace, role, evaluation=evaluation)
            notify("turn/started", turn={"id": "r"})
            first = dict(inputTokens=20, cachedInputTokens=4, outputTokens=6)
            later = dict(inputTokens=14, cachedInputTokens=8, outputTokens=7)
            total = {key: first[key] + later[key] for key in first}
            notify("thread/tokenUsage/updated", tokenUsage=dict(total=first, last=first))
            # 重复的累计值是状态通知，不能再计一次响应。
            notify("thread/tokenUsage/updated", tokenUsage=dict(total=first, last=first))
            if mode == "malformed_last":
                later["cachedInputTokens"] += 1
            notify("thread/tokenUsage/updated", tokenUsage=dict(total=total, last=later))
            if mode == "mismatched_totals":
                session.usage["input_tokens"] += 1
            notify("turn/completed", turn={"id": "r", "status": "completed"})
    finally:
        shutdown_llm_logging()

    rows = [json.loads(line) for line in (tmp_path / "llm.jsonl").read_text("utf8").splitlines()]
    [completed] = [row for row in rows if row["event"] == "turn.completed"]
    event = MonitorEvent.model_validate_json(json.dumps(completed))
    assert event.request_id == request and event.agent_call_id == agent
    assert event.input_tokens == (35 if mode == "mismatched_totals" else 34)
    assert event.cached_input_tokens == 12 and event.output_tokens == 13
    keys = ("first_input_tokens", "first_cached_input_tokens", "responses")
    if mode == "ordinary":
        assert tuple(completed[key] for key in keys) == (20, 4, 2)
        assert (event.first_input_tokens, event.first_cached_input_tokens, event.responses) == (
            20,
            4,
            2,
        )
        for broken in (
            dict(first_input_tokens=35),
            dict(first_input_tokens="private"),
            dict(first_cached_input_tokens=True),
            dict(first_cached_input_tokens=13),
            dict(responses=1),
            dict(responses=0),
            dict(responses=2**53),
            dict(event="chain.completed"),
        ):
            projected = MonitorEvent.model_validate_json(json.dumps(completed | broken))
            assert projected.input_tokens == 34
            assert all(getattr(projected, key) is None for key in keys)
    else:
        assert not any(key in completed for key in keys)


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


@pytest.mark.parametrize("mode", ["success", "no_id", "drain", "broken", "timeout", "oversized"])
def test_protocol_process(tmp_path: Path, mode: str) -> None:
    schema = tmp_path / "schema.json"
    schema.write_text('{"type":"object"}', encoding="utf8")
    path = tmp_path / "response.txt"
    events = CodexEvents(None)
    meter = TurnMeter()
    spawn = subprocess.Popen
    with (
        evaluation_workspace("gpt-test") as root,
        patch("workbench.logger.codex_events.log_event") as log,
        patch("workbench.models.swe_driver.subprocess.Popen") as popen,
    ):
        command = codex_command("codex", True)[1]
        command.extend(["--output-last-message", str(path), "--output-schema", str(schema), "-"])
        program = _FAKE_SERVER
        if mode == "broken":
            program = 'print("secret",flush=True)'
        if mode == "drain":
            program += 'sys.stdout.write("secret"*100000)'
        if mode == "no_id":
            program = program.replace('id="private",', "")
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

        if mode in ("success", "no_id", "drain"):
            run()
            if mode == "no_id":
                assert meter.tool_counts is None
                assert "item_id" not in str(log.call_args_list)
            else:
                assert meter.tool_counts == {"total": 1, "search": 1}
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


@pytest.mark.parametrize("code", ["internal_error", "timeout", "unavailable"])
def test_unknown_tool_outcome_aborts_before_responding_or_dispatching_next_step(code: str) -> None:
    with (
        evaluation_workspace("gpt-test") as root,
        patch("workbench.models.swe_driver.is_request_tracked", return_value=True),
        patch.object(
            agent_tools, "call_read_batch", return_value=[agent_tools._result(error=code)]
        ) as dispatch,
    ):
        session = _reader(root, Role.CODE_REVIEWER)
        with pytest.raises(MonitoringInterruptedError, match="停止调度"):
            _read_once(session)
        dispatch.assert_called_once()
        assert session.pending == b"" and not session.queued_reads
        with pytest.raises(MonitoringInterruptedError):
            swe_driver._check_tool_outcome("verify_python", agent_tools._result("部分已执行", code))


def test_confirmed_failures_are_distinct_from_missing_receipts() -> None:
    for code in ("parse_failed", "invalid_arguments", "access_denied", "not_found"):
        swe_driver._check_tool_outcome("search_code", agent_tools._result(error=code))
    swe_driver._check_tool_outcome(
        "verify_python", agent_tools._result("1 skipped", "check_failed", 0)
    )
    with pytest.raises(ValueError):
        swe_driver._check_tool_outcome("git_diff", dict(success=False, contentItems=[]))
