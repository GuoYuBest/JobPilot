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

from backend.config import DevelopmentLogSettings, DevelopmentSettings, ReasoningSettings
from workbench.agents import Role
from workbench.agents.prompts.shared_rules import CODE_QUALITY_RULES, COMMON_RULES, WORKBENCH_RULES
from workbench.agents.role_agents import PROJECT_PREFIX_CHARS, WORKBENCH_SCOPE
from workbench.agents.role_prompts import role_instructions
from workbench.logger import configure_llm_logging, log_event, request_context, shutdown_llm_logging
from workbench.logger.swe_usage import measure_trial
from workbench.models.codex_model import CodexChatModel, _split_warm_rules
from workbench.models.codex_workspace import CHILD_MARKER, evaluation_workspace


@pytest.mark.parametrize("common", [COMMON_RULES, WORKBENCH_RULES[COMMON_RULES]])
def test_warm_rules_match_only_fixed_role_prefix(common: str) -> None:
    expected = f"{common}\n\n{CODE_QUALITY_RULES}\n\n"
    # 资料中的相同文本不可充当角色边界。
    document = expected + "虚构项目文档，角色材料。"
    for role in Role:
        instructions = role_instructions(role, "task")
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
        (Role.PROJECT_MANAGER, None, False, None, "base"),
        (Role.PROJECT_MANAGER, "document", False, "high", "planner"),
        (Role.PROJECT_MANAGER, "breakdown", False, None, "planner"),
        (Role.BACKEND_DEVELOPER, "task", True, "xhigh", "expert"),
        (Role.BACKEND_DEVELOPER, "repair", True, "medium", "planner"),
        (Role.FRONTEND_DEVELOPER, "repair", True, "high", "expert"),
        (Role.TEST_ENGINEER, "test", True, "low", "base"),
        (Role.CODE_REVIEWER, "review", False, "high", "expert"),
        (Role.BACKEND_DEVELOPER, "task", True, None, "base"),
        (Role.BACKEND_DEVELOPER, "task", False, "high", "base"),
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
