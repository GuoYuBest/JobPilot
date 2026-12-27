"""工作台主角色后端与单次请求配置。所有外部模型调用均使用模拟。"""

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from backend.config import (
    DevelopmentLogSettings,
    DevelopmentSettings,
    get_assist_llm,
    get_development_settings,
)
from backend.config.settings import LocalModels
from workbench.agents import Role
from workbench.logger import shutdown_llm_logging
from workbench.models.codex_model import CodexChatModel
from workbench.workflow.entry import ChatRequest, run_development, run_pilot


@pytest.fixture
def local(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Mock]:
    settings = DevelopmentSettings(
        enabled=True,
        allow_writes=True,
        standard_tools=True,
        logging=DevelopmentLogSettings(directory=tmp_path),
    )
    monkeypatch.setattr("backend.config._development", settings)
    monkeypatch.setattr("workbench.workflow.entry._service", None)
    monkeypatch.setattr("workbench.agents.role_agents._agents", {})
    monkeypatch.setattr(
        "workbench.agents.role_agents.load_project_documents", lambda *args, **kwargs: ["模拟规则"]
    )
    monkeypatch.setattr(
        "workbench.workflow.task_store._get_task_path", lambda: tmp_path / "tasks.db"
    )
    monkeypatch.delenv("JOBPILOT_CODEX_CHILD", raising=False)
    with (
        patch("workbench.models.agent_runtime.run_gemma", side_effect=AssertionError) as gemma,
        patch.object(CodexChatModel, "_generate", side_effect=AssertionError) as codex,
    ):
        try:
            yield codex
            gemma.assert_not_called()
        finally:
            shutdown_llm_logging()


@pytest.mark.parametrize(
    ("text", "execute", "targets"),
    [
        ("只读", False, ()),
        ("执行", True, ()),
        ("仅测试", True, ("tests/test_example.py",)),
        (ChatRequest(text="对话"), False, ()),
    ],
)
def test_reject_gemma_role_before_model(
    local: Mock, text: str | ChatRequest, execute: bool, targets: tuple[str, ...]
) -> None:
    result = run_development(text, agent="gemma", execute=execute, test_targets=targets)
    assert result.status == "unavailable"
    assert result.request_id is None and result.monitor_url is None
    local.assert_not_called()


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
        assert model.role is Role.PILOT
        monkeypatch.setattr("backend.config._development", updated)
        monkeypatch.setattr("backend.config._local_models", selected)
        message = AIMessage(content='{"task_id":"test-pilot","action":"stop","reason":"模拟复核"}')
        return ChatResult(generations=[ChatGeneration(message=message)])

    with patch.object(CodexChatModel, "_generate", new=generate):
        assert run_pilot("先检查日志", task_id="test-pilot").action == "stop"
        assert run_pilot("再检查配置", task_id="test-pilot").action == "stop"

    assert observed == [(original, "gemma4:12b"), (updated, "gemma3:4b")]


def test_unreadable_defaults_do_not_start_pilot(local: Mock) -> None:
    with (
        patch("workbench.workflow.entry.capture_development_snapshot", side_effect=ValueError),
        pytest.raises(ValueError),
    ):
        run_pilot("只读检查", task_id="test-pilot")
    local.assert_not_called()
