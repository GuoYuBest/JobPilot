"""真实分类链、角色图和监测日志。模型、沙箱和项目材料只用虚构数据。"""

import io
import json
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock, patch

import pytest
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tracers.context import collect_runs

from backend.config import (
    DevelopmentLogSettings,
    DevelopmentSettings,
    get_assist_llm,
    get_development_settings,
)
from backend.config.settings import LlmSettings, LocalModels
from workbench.agents import ROLE_REGISTRY, Role
from workbench.logger import shutdown_llm_logging
from workbench.models.codex_model import CodexChatModel
from workbench.monitor.backend.monitor_events import MonitorEvent
from workbench.tools import agent_tools
from workbench.workflow import __main__ as cli
from workbench.workflow.entry import ChatRequest, run_development
from workbench.workflow.intent.execution_report import ExecutionReport, StandaloneTestReport
from workbench.workflow.intent.output_schema import render_output_schema


def _decision(role: Role, intent: str = "discussion") -> dict[str, object]:
    return dict(
        intent=intent,
        summary="模拟需求",
        targets=[dict(role=role.value, capability=ROLE_REGISTRY[role].capability, optional=False)],
        question=None,
    )


def _reply(payload: object) -> AIMessage:
    return AIMessage(
        content=json.dumps(payload, ensure_ascii=False),
        response_metadata=dict(model="gemma4:12b", done=True, done_reason="stop"),
        usage_metadata=dict(input_tokens=42, output_tokens=7, total_tokens=49),
    )


def _answer(value: object) -> AIMessage:
    return _reply(dict(action="answer", args=value))


@pytest.fixture
def local(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Mock]:
    settings = DevelopmentSettings(
        enabled=True,
        allow_writes=True,
        standard_tools=True,
        logging=DevelopmentLogSettings(directory=tmp_path),
    )
    monkeypatch.setattr("backend.config._development", settings)
    monkeypatch.setattr("workbench.workflow.intent.intent_router._router", None)
    monkeypatch.setattr("workbench.workflow.entry._service", None)
    monkeypatch.setattr("workbench.agents.role_agents._agents", {})
    monkeypatch.setattr(
        "workbench.agents.role_agents.load_project_documents", lambda *args, **kwargs: ["模拟规则"]
    )
    monkeypatch.setattr(
        "workbench.workflow.task_store._get_task_path", lambda: tmp_path / "tasks.db"
    )
    monkeypatch.setattr("workbench.workflow.entry.save_request_summary", Mock())
    monkeypatch.setattr("workbench.models.gemma_agent.resolve_codex_cli", lambda _: sys.executable)
    model = LlmSettings.model_validate(dict(model="gemma4:12b", base_url="http://127.0.0.1:11434"))
    monkeypatch.setattr("workbench.models.gemma_agent.get_local_llm", lambda: model)
    monkeypatch.delenv("JOBPILOT_CODEX_CHILD", raising=False)
    client = Mock(callbacks=None, verbose=False)
    with (
        patch("backend.llm.ollama_client.create_ollama", return_value=client),
        patch.object(
            CodexChatModel, "_generate", side_effect=AssertionError("禁止自动切换后端")
        ) as remote,
        patch.object(
            agent_tools, "call_tool", return_value=agent_tools._result("synthetic-private")
        ) as tool,
    ):
        try:
            yield Mock(invoke=client.invoke, tool=tool)
            remote.assert_not_called()
        finally:
            shutdown_llm_logging()


def _use_gemma(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_development_settings().model_copy(update={"agent_provider": "gemma"})
    monkeypatch.setattr("backend.config._development", settings)


@pytest.mark.parametrize("role", list(Role))
def test_read_only_loop_and_metrics(
    local: Mock, role: Role, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_gemma(monkeypatch)
    local.invoke.side_effect = [
        _reply(_decision(role)),
        _reply(dict(action="read_batch", args={"items": ["sample.py"]})),
        _answer("模拟答复"),
    ]
    with collect_runs() as runs:
        result = run_development("只读分析")
    assert not runs.traced_runs
    assert (result.status, result.roles, result.message) == ("routed", (role,), "模拟答复")
    assert local.tool.call_args.args[2:] == (False, "read_batch", {"items": ["sample.py"]})
    assert local.invoke.call_count == 3
    assert "synthetic-private" in local.invoke.call_args.args[0][-1].text
    actions = local.invoke.call_args.kwargs["format"]["anyOf"]
    assert actions[0]["properties"]["args"] == {"type": "string"}
    raw = (tmp_path / "llm.jsonl").read_text(encoding="utf8")
    assert "synthetic-private" not in raw and "模拟答复" not in raw and "sample.py" not in raw
    events = [MonitorEvent.model_validate_json(line) for line in raw.splitlines()]
    assert {row.request_id for row in events} == {result.request_id}
    requested = [row for row in events if row.event == "gemma.requested"]
    assert len(requested) == 2
    assert all(row.model == "gemma4:12b" and row.model_source == "requested" for row in requested)
    turns = [row for row in events if row.event == "turn.completed"]
    assert len(turns) == 3 and all(
        row.input_tokens == 42 and row.cached_input_tokens is None for row in turns
    )


@pytest.mark.parametrize(
    ("role", "execute"), [(Role.BACKEND_DEVELOPER, True), (Role.TEST_ENGINEER, False)]
)
def test_no_unauthorized_execution(local: Mock, role: Role, execute: bool) -> None:
    local.invoke.side_effect = [_reply(_decision(role, "execution"))]
    result = run_development(
        "执行模拟需求",
        agent="gemma",
        execute=execute,
        test_targets=("tests/test_example.py",) if execute else (),
    )
    assert result.status == "unavailable" and local.invoke.call_count == 1
    local.tool.assert_not_called()


@pytest.mark.parametrize(
    ("results", "required"),
    [
        ((), 1),
        ((True,), 1),
        ((True,), 2),
        ((False,), 1),
        ((True, False), 2),
        ((False, True), 2),
        ((True, True), 2),
    ],
)
def test_verification_needs_tool_evidence(
    local: Mock, results: tuple[bool, ...], required: int
) -> None:
    report = dict(
        status="completed",
        message="模拟测试通过",
        handoff=None,
        reuse_review=dict(
            checks=[
                dict(
                    source="project",
                    interface="pytest",
                    decision="reused",
                    reason="已有用例",
                    verification="1 passed",
                )
            ],
            langchain_not_applicable_reason="离线单测无需模型",
        ),
    )
    steps = [_reply(_decision(Role.TEST_ENGINEER, "execution"))]
    for index in range(len(results)):
        steps.append(_reply(dict(action="run_tests", args={"path": f"tests/test_{index}.py"})))
    local.tool.side_effect = [
        agent_tools._result("1 passed")
        if ok
        else agent_tools._result("1 failed", "check_failed", 1)
        for ok in results
    ]
    local.invoke.side_effect = [*steps, _answer(report)]
    result = run_development(
        "只运行模拟用例",
        agent="gemma",
        execute=True,
        test_targets=tuple(f"tests/test_{i}.py" for i in range(required)),
    )
    assert local.tool.call_count == len(results)
    passed = len(results) == required and all(results)
    assert result.status == ("routed" if passed else "error")
    if passed:
        assert local.tool.call_args.args[2:4] == (True, "run_tests")
        assert result.reuse_reviews
        rendered = render_output_schema(StandaloneTestReport)
        assert len(rendered) < len(render_output_schema(ExecutionReport))
        for turn in local.invoke.call_args_list[1:]:
            prompt = turn.args[0][0].text
            assert rendered in prompt and "DevelopmentHandoff" not in prompt
            schema = turn.kwargs["format"]
            answer = schema["anyOf"][0]["properties"]
            assert answer["action"] == {"const": "answer"}
            assert {**answer["args"], "$defs": schema["$defs"]} == json.loads(rendered)
            assert "handoff" in answer["args"]["required"]
            assert answer["args"]["properties"]["handoff"] == {"type": "null"}


@pytest.mark.parametrize("missing", [True, False])
def test_standalone_test_requires_explicit_null_handoff(local: Mock, missing: bool) -> None:
    report: dict[str, object] = dict(status="blocked", message="缺少依赖", reuse_review=None)
    if not missing:
        report["handoff"] = dict(
            change="开发改动", verification="已检查", passed=True, root_cause=None, locations=[]
        )
    local.invoke.side_effect = [_reply(_decision(Role.TEST_ENGINEER, "execution")), _answer(report)]
    result = run_development(
        "只运行模拟用例", agent="gemma", execute=True, test_targets=("tests/test_0.py",)
    )
    assert result.status == "error" and local.invoke.call_count == 2
    local.tool.assert_not_called()


@pytest.mark.parametrize("failure", ["repeat", "unauthorized", "limit", "bad", "lost"])
def test_stop_on_invalid_action_or_result(local: Mock, failure: str) -> None:
    action = _reply(dict(action="git_status", args={}))
    cases: dict[str, list[object]] = {
        "repeat": [action, action],
        "unauthorized": [_reply(dict(action="run_tests", args={"path": "tests/test_example.py"}))],
        "limit": [_reply(dict(action="read_batch", args={"items": [f"{i}.py"]})) for i in range(5)],
        "bad": [_reply({"action": "answer", "args": "ok", "extra": 1})],
        "lost": [RuntimeError("private-error")],
    }
    steps = cases[failure]
    local.invoke.side_effect = [_reply(_decision(Role.TEST_ENGINEER)), *steps]
    result = run_development("只读问题", agent="gemma")
    assert result.status == "error" and "private-error" not in result.message
    assert local.tool.call_count == {"repeat": 1, "limit": 4}.get(failure, 0)
    assert local.invoke.call_count == 1 + len(steps)


def test_budget_chat_and_bad_provider_stop_before_model(local: Mock) -> None:
    with patch("workbench.workflow.entry.get_debug", return_value=True):
        assert run_development("模拟", agent="gemma").status == "unavailable"
    assert run_development("字" * 12000, agent="gemma").status == "error"
    assert run_development(ChatRequest(text="模拟"), agent="gemma").status == "unavailable"
    assert run_development("模拟", agent="other").status == "unavailable"  # type: ignore[arg-type]
    local.invoke.assert_not_called()


def test_gemma_default_does_not_grant_chat_or_execution(
    local: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_gemma(monkeypatch)
    assert run_development(ChatRequest(text="模拟")).status == "unavailable"
    assert run_development("执行", execute=True).status == "unavailable"
    assert run_development("只读", agent="").status == "unavailable"  # type: ignore[arg-type]
    local.invoke.assert_not_called()


def test_unreadable_defaults_do_not_start_an_agent(local: Mock) -> None:
    with patch("workbench.workflow.entry.capture_development_snapshot", side_effect=ValueError):
        result = run_development("只读")
    assert result.status == "error" and result.request_id and result.monitor_url
    local.invoke.assert_not_called()


def test_changed_preference_applies_only_to_next_request(
    local: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    decision = _reply(_decision(Role.CODE_REVIEWER))
    replies = iter([decision, AIMessage(content="原请求")])

    def generate(*args: object, **kwargs: object) -> ChatResult:
        message = next(replies)
        if message is decision:
            _use_gemma(monkeypatch)
        return ChatResult(generations=[ChatGeneration(message=message)])

    local.invoke.side_effect = [decision, _answer("新请求")]
    with patch.object(CodexChatModel, "_generate", side_effect=generate):
        assert run_development("首次审查").message == "原请求"
        local.invoke.assert_not_called()
        assert run_development("再次审查").message == "新请求"
    assert local.invoke.call_count == 2


def test_role_adapters_follow_the_snapshot_at_request_start(
    local: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = get_development_settings()
    updated = original.model_copy(update={"project_retrieval": "static"})
    models = LocalModels.model_validate(
        {
            "llm": {"model": "gemma4:12b", "base_url": "http://127.0.0.1:11434"},
            "assistance": {"default_model": "gemma4:12b"},
        }
    )
    selected = models.model_copy(
        update={"assistance": models.assistance.model_copy(update={"default_model": "gemma3:4b"})}
    )
    monkeypatch.setattr("backend.config._local_models", models)
    observed: list[tuple[DevelopmentSettings, str | None]] = []

    def generate(model: CodexChatModel, *args: object, **kwargs: object) -> ChatResult:
        observed.append((model.settings, get_assist_llm("retrieval").model))
        if model.role is None:
            monkeypatch.setattr("backend.config._development", updated)
            monkeypatch.setattr("backend.config._local_models", selected)
            message = _reply(_decision(Role.CODE_REVIEWER))
        else:
            message = AIMessage(content="核对完成")
        return ChatResult(generations=[ChatGeneration(message=message)])

    with patch.object(CodexChatModel, "_generate", new=generate):
        assert run_development("先检查日志").status == "routed"
        assert run_development("再检查配置").status == "routed"
    assert observed == [(original, "gemma4:12b")] * 2 + [(updated, "gemma3:4b")] * 2


@pytest.mark.parametrize("gemma_default", [False, True])
def test_parallel_backends_share_role_without_crossing_requests(
    local: Mock, monkeypatch: pytest.MonkeyPatch, gemma_default: bool
) -> None:
    if gemma_default:
        _use_gemma(monkeypatch)
    barrier = Barrier(2, timeout=10)
    decision = _decision(Role.BACKEND_DEVELOPER)

    def generate(*args: object, **kwargs: object) -> ChatResult:
        barrier.wait()
        return ChatResult(generations=[ChatGeneration(message=next(remote))])

    def invoke(*args: object, **kwargs: object) -> AIMessage:
        barrier.wait()
        return next(offline)

    remote = iter([_reply(decision), AIMessage(content="模拟默认")])
    offline = iter([_reply(decision), _answer("模拟本机")])
    local.invoke.side_effect = invoke
    with (
        patch.object(CodexChatModel, "_generate", side_effect=generate),
        ThreadPoolExecutor(2) as workers,
    ):
        first = workers.submit(
            run_development, "远端请求", agent="codex" if gemma_default else None
        )
        second = workers.submit(
            run_development, "本机请求", agent=None if gemma_default else "gemma"
        )
        assert first.result().message == "模拟默认"
        assert second.result().message == "模拟本机"
        assert first.result().request_id != second.result().request_id


@pytest.mark.parametrize("arguments", [[], ["--agent", "gemma"]])
def test_cli_selection(local: Mock, monkeypatch: pytest.MonkeyPatch, arguments: list[str]) -> None:
    if not arguments:
        _use_gemma(monkeypatch)
    local.invoke.side_effect = [_reply(_decision(Role.CODE_REVIEWER)), _answer("只读结论")]
    monkeypatch.setattr(sys, "argv", ["workflow", *arguments])
    output = io.BytesIO()
    monkeypatch.setattr(sys, "stdin", Mock(buffer=io.BytesIO(b"review")))
    monkeypatch.setattr(sys, "stdout", Mock(buffer=output))
    assert cli.main() == 0
    assert json.loads(output.getvalue())["message"] == "只读结论"


@pytest.mark.parametrize(
    "path",
    [
        "tests/test_b.py",
        "tests/test_a.py",
        "tests/test_a.py::test_two",
        ["tests/test_a.py::test_one", "tests/test_b.py"],
    ],
)
def test_execution_scope_cannot_be_changed_by_model(local: Mock, path: object) -> None:
    local.invoke.side_effect = [
        _reply(_decision(Role.TEST_ENGINEER, "execution")),
        _reply(dict(action="run_tests", args={"path": path})),
    ]
    result = run_development(
        "只运行 tests/test_a.py::test_one",
        agent="gemma",
        execute=True,
        test_targets=("tests/test_a.py::test_one",),
    )
    assert result.status == "error" and local.invoke.call_count == 2
    local.tool.assert_not_called()


def test_host_must_grant_valid_targets(local: Mock) -> None:
    for targets in [(), ("../test_bad.py",), ("tests/test_a.py", "tests/test_a.py")]:
        assert (
            run_development("模拟测试", agent="gemma", execute=True, test_targets=targets).status
            == "unavailable"
        )
    assert (
        run_development("模拟测试", agent="gemma", test_targets=("tests/test_a.py",)).status
        == "unavailable"
    )
    local.invoke.assert_not_called()
