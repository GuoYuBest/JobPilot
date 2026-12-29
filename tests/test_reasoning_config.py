"""只检查本地配置和模拟传输层收到的参数，不启动模型。"""

import json
import sys
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import pytest
from langchain_core.messages import HumanMessage, SystemMessage, get_buffer_string
from langchain_core.runnables.config import set_config_context
from pydantic import ValidationError

from backend.config import (
    DevelopmentLogSettings,
    DevelopmentSettings,
    DevelopmentSnapshot,
    ReasoningSettings,
)
from workbench.agents import ROLE_PROMPTS, Role
from workbench.agents.pilot import PilotDecision
from workbench.agents.prompts.shared_rules import CODE_QUALITY_RULES, COMMON_RULES, WORKBENCH_RULES
from workbench.agents.role_agents import PROJECT_PREFIX_CHARS, WORKBENCH_SCOPE
from workbench.logger import configure_llm_logging, log_event, request_context, shutdown_llm_logging
from workbench.logger.codex_events import CodexEvents
from workbench.logger.llm_log import PILOT_ROLE_SETTINGS_EVENT
from workbench.logger.swe_usage import TurnMeter, measure_trial
from workbench.models import swe_driver
from workbench.models.codex_model import CodexChatModel, _split_warm_rules
from workbench.models.codex_workspace import CHILD_MARKER, codex_command, evaluation_workspace
from workbench.workflow import entry, task_store
from workbench.workflow.agent_settings import RoleSettings, save_agent_settings


@pytest.mark.parametrize("common", [COMMON_RULES, WORKBENCH_RULES[COMMON_RULES]])
def test_warm_rules_match_only_fixed_role_prefix(common: str) -> None:
    expected = f"{common}\n\n{CODE_QUALITY_RULES}\n\n"
    # 资料中的相同文本不可充当角色边界。
    document = expected + "虚构项目文档，角色材料。"
    for role in ROLE_PROMPTS:
        instructions = ROLE_PROMPTS[role]
        assert instructions.startswith(COMMON_RULES)
        instructions = common + instructions[len(COMMON_RULES) :]
        body = document + instructions
        shared, child = _split_warm_rules(body, len(instructions))
        assert shared == expected and child == document + instructions[len(expected) :]
        assert child.startswith(document) and len(shared) + len(child) == len(body)
        for invalid in (None, True, 0, -1, len(body) + 1, len(instructions) - 1):
            assert _split_warm_rules(body, invalid) == ("", body)
        changed = document + instructions.replace(CODE_QUALITY_RULES, "已更新")
        assert _split_warm_rules(changed, len(changed) - len(document)) == ("", changed)


def test_reasoning_defaults_and_local_limits() -> None:
    settings = DevelopmentSettings.model_validate({"role_model": "original"})
    assert settings.resolve_role() == ("original", None)
    assert settings.resolve_role("low") == ("original", "low")
    assert settings.resolve_role("xhigh") == ("original", "high")
    assert settings.resolve_role("low", planning=True) == ("original", "medium")
    assert DevelopmentSettings().resolve_role("medium") == (None, "medium")
    custom = DevelopmentSettings(
        reasoning=ReasoningSettings(planning=None, maximum="xhigh", xhigh="custom")
    )
    assert custom.resolve_role("xhigh") == ("custom", "xhigh")
    assert custom.resolve_role(planning=True) == (None, None)
    with pytest.raises(ValueError, match="推理档位"):
        settings.resolve_role("arbitrary-model")


@pytest.mark.parametrize(
    "config",
    [{"low": "bad --model"}, {"maximum": "free"}, {"planning": "unknown"}, {"turbo": "any"}],
)
def test_reject_invalid_reasoning_config(config: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        DevelopmentSettings.model_validate({"reasoning": config})


@pytest.mark.parametrize(
    ("role", "phase", "granted", "requested", "expected_model"),
    [
        (None, None, False, "high", "classifier"),
    ],
)
@pytest.mark.parametrize("mode", ["regular", "fixed", "runtime"])
def test_role_command_and_metrics(
    mode: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    role: Role | None,
    phase: str | None,
    granted: bool,
    requested: str | None,
    expected_model: str,
) -> None:
    monkeypatch.delenv(CHILD_MARKER, raising=False)
    settings = DevelopmentSettings(
        enabled=True,
        allow_writes=True,
        standard_tools=phase == "review",
        intent_model="classifier",
        role_model="base",
        reasoning=ReasoningSettings(medium="planner", high="expert", xhigh="unavailable"),
    )
    model = CodexChatModel(settings=settings, role=role, cache=False)
    metrics: dict[str, object] = {}
    messages = [
        SystemMessage(
            content="虚构规则", additional_kwargs={WORKBENCH_SCOPE: True, PROJECT_PREFIX_CHARS: 2}
        ),
        HumanMessage(content="虚构请求"),
    ]

    contracts: list[str] = []

    def simulate_reply(command: list[str], **kwargs: object) -> None:
        if "--output-schema" in command:
            schema = Path(command[command.index("--output-schema") + 1])
            contracts.append(json.loads(schema.read_text(encoding="utf-8"))["title"])
        output = Path(command[command.index("--output-last-message") + 1])
        output.write_text("模拟答复", encoding="utf-8")

    configure_llm_logging(DevelopmentLogSettings(directory=tmp_path))
    try:
        with (
            request_context() as request_id,
            measure_trial(),
            evaluation_workspace("calibrated", runtime_policy=mode == "runtime")
            if mode != "regular"
            else nullcontext(),
            patch("workbench.models.codex_model.resolve_codex_cli", return_value=sys.executable),
            patch("workbench.models.codex_model.build_source_context", return_value="虚构片段"),
            patch("workbench.models.codex_process.subprocess.run") as run,
            patch("workbench.models.codex_process.run_execution") as execute,
            patch("workbench.models.codex_process.run_metered") as standard,
            patch(
                "workbench.models.codex_model.get_buffer_string", wraps=get_buffer_string
            ) as render,
            set_config_context(
                {
                    "configurable": {
                        "jobpilot_request_id": request_id,
                        "jobpilot_execution_role": role if granted else None,
                        "jobpilot_phase": phase,
                        "jobpilot_effort": requested,
                        "jobpilot_model": "untrusted",
                        "jobpilot_metrics": metrics,
                    }
                }
            ) as context,
        ):
            log_event("request.started", "开发请求开始", authorized=True, entry="manual")
            transport = (
                standard
                if mode != "regular" or (role is not None and (phase or settings.standard_tools))
                else execute
                if granted
                else run
            )
            transport.side_effect = simulate_reply
            assert context.run(model.invoke, messages).text == "模拟答复"
            transport.assert_called_once()
            command = transport.call_args.args[0]
            prompt = transport.call_args.kwargs["input" if transport is run else "prompt"].decode()
    finally:
        shutdown_llm_logging()
    if mode == "fixed":
        expected_model = "calibrated"
    if transport is standard:
        assert transport.call_args.kwargs["evaluation_effort"] == "low"
    if mode != "regular":
        assert "mcp_servers={}" in command
        assert "sandbox_workspace_write.network_access=false" in command
    assert command.count("--model") == 1
    assert command[command.index("--model") + 1] == expected_model
    assert "untrusted" not in command
    expected_contract = {
        "document": "RequirementAnalysis",
        "breakdown": "TaskBreakdown",
        "review": "ReviewReport",
        "test": "IndependentTestReport",
        "task": "ExecutionReport",
        "repair": "ExecutionReport",
    }
    assert contracts == (
        [expected_contract[phase]]
        if phase and (granted or phase in ("document", "breakdown", "review"))
        else []
    )
    flags = [item for item in command if item.startswith("model_reasoning_effort=")]
    effort = "medium" if mode == "regular" and role is not None else "low"
    assert flags == [f'model_reasoning_effort="{effort}"']
    assert command[command.index(flags[0]) - 1] == "-c"
    if settings.standard_tools:
        assert "虚构片段" in prompt
        # 未启用预算时，未经增补的完整消息只序列化一次。
        assert sum(len(call.args[0]) == 3 for call in render.call_args_list) == 1
    assert metrics == {
        "model": expected_model,
        "effort": effort,
        "context_chars": len(prompt),
    }


def test_pilot_reads_frozen_effort_and_model_across_calls(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(CHILD_MARKER, raising=False)
    monkeypatch.setenv("CODEX_THREAD_ID", "f" * 32)
    monkeypatch.setattr(task_store, "_get_task_path", lambda: tmp_path / "tasks.db")
    settings = DevelopmentSettings(
        enabled=True, role_model="gpt-synthetic", logging=DevelopmentLogSettings(directory=tmp_path)
    )
    dev_snapshot = DevelopmentSnapshot(development=settings, local_models=None)
    monkeypatch.setattr(entry, "capture_development_snapshot", lambda: dev_snapshot)
    monkeypatch.setattr("workbench.models.codex_model.resolve_codex_cli", lambda _: sys.executable)
    monkeypatch.setattr(
        "workbench.models.codex_catalog.agent_effort_options",
        lambda _: ("gpt-synthetic", ("low", "high")),
    )
    monkeypatch.setattr(
        "workbench.agents.role_agents.load_project_documents",
        lambda *args, **kwargs: ["虚构项目规则"],
    )
    task, next_task = "a" * 32, "b" * 32
    first = RoleSettings(effort="high", model="gpt-synthetic")
    second = RoleSettings(effort="low", model="gpt-synthetic")
    calls = iter(((task, "plan", first), (task, "stop", first), (next_task, "plan", second)))

    def mock_transport(command: list[str], **kwargs: object) -> None:
        task_id, action, frozen = next(calls)
        effort = frozen.effort
        assert command[command.index("--model") + 1] == frozen.model
        assert [item for item in command if item.startswith("model_reasoning_effort=")] == [
            f'model_reasoning_effort="{effort}"'
        ]
        assert kwargs["pilot_effort"] == effort
        payload = kwargs["prompt"]
        assert isinstance(payload, bytes)
        text = payload.decode()
        assert ROLE_PROMPTS[Role.PILOT] in text
        reply = Path(command[command.index("--output-last-message") + 1])
        reply.write_text(
            json.dumps({"task_id": task_id, "action": action, "reason": "模拟决定"}),
            encoding="utf-8",
        )

    try:
        save_agent_settings("pilot", first, revision=0)
        with patch("workbench.models.codex_process.run_metered", side_effect=mock_transport):
            decision = entry.begin_pilot_planning("首轮", task_id=task, submission_id="c" * 32)
            assert isinstance(decision, PilotDecision) and decision.action == "plan"
            save_agent_settings("pilot", second, revision=1)
            assert (
                entry.review_pilot_manager("复核", dispatch=decision, report=None).action == "stop"
            )
            next_decision = entry.begin_pilot_planning(
                "下一轮", task_id=next_task, submission_id="d" * 32
            )
            assert isinstance(next_decision, PilotDecision) and next_decision.action == "plan"
        with pytest.raises(StopIteration):
            next(calls)
    finally:
        shutdown_llm_logging()
    events_text = (tmp_path / "llm.jsonl").read_text(encoding="utf-8")
    recorded = [
        event
        for event in map(json.loads, events_text.splitlines())
        if event["event"] == PILOT_ROLE_SETTINGS_EVENT
    ]
    assert [
        (
            event["request_id"],
            event["settings_role"],
            event["settings_revision"],
            event["settings_effort"],
        )
        for event in recorded
    ] == [(task, "pilot", 1, "high"), (task, "pilot", 1, "high"), (next_task, "pilot", 2, "low")]


def test_pilot_frozen_effort_cannot_override_live_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(CHILD_MARKER, raising=False)
    monkeypatch.setenv("CODEX_THREAD_ID", "f" * 32)
    monkeypatch.setattr(task_store, "_get_task_path", lambda: tmp_path / "tasks.db")
    settings = DevelopmentSettings(
        enabled=True, role_model="gpt-current", logging=DevelopmentLogSettings(directory=tmp_path)
    )
    monkeypatch.setattr(
        entry,
        "capture_development_snapshot",
        lambda: DevelopmentSnapshot(development=settings, local_models=None),
    )
    monkeypatch.setattr("workbench.models.codex_model.resolve_codex_cli", lambda _: sys.executable)
    monkeypatch.setattr(
        "workbench.models.codex_catalog.agent_effort_options",
        lambda _: ("gpt-current", ("low", "high")),
    )
    monkeypatch.setattr(
        "workbench.agents.role_agents.load_project_documents",
        lambda *args, **kwargs: ["虚构项目规则"],
    )
    save_agent_settings("pilot", RoleSettings(effort="high", model="gpt-old"), revision=0)

    try:
        with patch("workbench.models.codex_process.run_metered") as run:
            with pytest.raises(ValueError, match="模型.*冻结"):
                entry.begin_pilot_planning("首轮", task_id="a" * 32, submission_id="b" * 32)
            run.assert_not_called()
    finally:
        shutdown_llm_logging()


@pytest.mark.parametrize("fault", [None, "effort", "model"])
def test_pilot_configured_turn_requires_matching_handshake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str | None
) -> None:
    monkeypatch.setattr("workbench.models.codex_workspace._PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(task_store, "_get_task_path", lambda: tmp_path / "tasks.db")
    monkeypatch.setattr(swe_driver, "is_request_tracked", lambda _: True)
    _, command = codex_command("codex", False, native_role=True, pilot=True, pilot_effort="high")
    with request_context("a" * 32):
        driver = swe_driver._Session(
            [*command, "--model", "gpt-synthetic", "-"],
            tmp_path,
            b"synthetic prompt",
            CodexEvents(Role.PILOT),
            TurnMeter("pilot"),
            evaluation=False,
            native_role=True,
            pilot_effort="high",
        )
        driver.receive(b'{"id":1,"result":{}}')
        driver.receive(b'{"id":7,"result":{"config":{"mcp_servers":{}}}}')
        thread_request = json.loads(driver.pending.splitlines()[-1])
        assert thread_request["method"] == "thread/start"
        assert thread_request["params"]["model"] == "gpt-synthetic"
        handshake = {
            "activePermissionProfile": {"id": ":danger-full-access"},
            "approvalPolicy": "never",
            "model": "gpt-synthetic" if fault != "model" else "wrong-model",
            "modelProvider": "test",
            "reasoningEffort": "high" if fault != "effort" else "medium",
            "cwd": str(tmp_path),
            "runtimeWorkspaceRoots": [str(tmp_path)],
            "sandbox": {"type": "dangerFullAccess"},
            "thread": {
                "ephemeral": True,
                "id": "019a93a2-0000-7000-8000-000000000001",
                "status": {"type": "idle"},
                "cwd": str(tmp_path),
                "canAcceptDirectInput": True,
                "turns": [],
            },
        }
        payload = json.dumps({"id": 2, "result": handshake}).encode()
        if fault is not None:
            with pytest.raises(ValueError, match="无法确认"):
                driver.receive(payload)
            assert b"turn/start" not in driver.pending
            return
        driver.receive(payload)
        turn = json.loads(driver.pending.splitlines()[-1])
        assert turn["method"] == "turn/start" and turn["params"]["effort"] == "high"
