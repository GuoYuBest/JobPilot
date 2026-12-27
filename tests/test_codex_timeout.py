"""核对未授权执行的模型调用时限和旧角色退役约束。"""

import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables.config import set_config_context

from backend.config import DevelopmentLogSettings, DevelopmentSettings
from workbench.agents import LEGACY_ROLES, Role
from workbench.agents.role_agents import WORKBENCH_SCOPE
from workbench.logger import configure_llm_logging, log_event, request_context, shutdown_llm_logging
from workbench.models.codex_model import CodexChatModel
from workbench.models.codex_workspace import CHILD_MARKER


@pytest.fixture
def tracked_request(tmp_path: Path) -> Iterator[str]:
    configure_llm_logging(DevelopmentLogSettings(directory=tmp_path))
    try:
        with request_context() as request_id:
            log_event("request.started", "开发请求开始", authorized=True, entry="manual")
            yield request_id
    finally:
        shutdown_llm_logging()


@pytest.mark.parametrize("role", [None, Role.PILOT])
@pytest.mark.parametrize("allow_writes", [False, True])
def test_timeout_applies_without_execution_authorization(
    monkeypatch: pytest.MonkeyPatch,
    tracked_request: str,
    role: Role | None,
    allow_writes: bool,
) -> None:
    monkeypatch.delenv(CHILD_MARKER, raising=False)
    settings = DevelopmentSettings(enabled=True, allow_writes=allow_writes, timeout_seconds=45)
    model = CodexChatModel(settings=settings, role=role, cache=False)
    messages = [
        SystemMessage(content="模拟工作台规则", additional_kwargs={WORKBENCH_SCOPE: True}),
        HumanMessage(content="模拟请求"),
    ]
    with (
        patch("workbench.models.codex_workspace.shutil.which", return_value=sys.executable),
        patch("workbench.models.codex_process.subprocess.run") as run,
        patch("workbench.models.codex_process.run_execution") as execute,
        patch("workbench.models.codex_process.run_metered") as metered,
        set_config_context({"configurable": {"jobpilot_request_id": tracked_request}}) as context,
    ):
        transport, bypassed = (metered, run) if role is Role.PILOT else (run, metered)
        transport.side_effect = subprocess.TimeoutExpired("mock", 45)
        with pytest.raises(subprocess.TimeoutExpired):
            context.run(model._generate, messages)
        transport.assert_called_once()
        bypassed.assert_not_called()
        execute.assert_not_called()
        command = transport.call_args.args[0]
        sandbox = "danger-full-access" if role is Role.PILOT else "read-only"
        assert command[command.index("--sandbox") + 1] == sandbox
        assert transport.call_args.kwargs["timeout"] == 45


@pytest.mark.parametrize("role", LEGACY_ROLES)
def test_retired_role_cannot_launch_cli_with_a_fresh_grant(
    monkeypatch: pytest.MonkeyPatch, tracked_request: str, role: Role
) -> None:
    monkeypatch.delenv(CHILD_MARKER, raising=False)
    model = CodexChatModel(settings=DevelopmentSettings(enabled=True, allow_writes=True), role=role)
    config = {"jobpilot_execution_role": role, "jobpilot_request_id": tracked_request}
    with (
        patch("workbench.models.codex_workspace.shutil.which") as resolve,
        set_config_context({"configurable": config}) as context,
        pytest.raises(ValueError, match="已退役"),
    ):
        context.run(model._generate, [HumanMessage(content="模拟旧角色执行")])
    resolve.assert_not_called()


@pytest.mark.parametrize("supplied_id", [None, "-", "different"])
def test_pilot_without_matching_request_cannot_launch_cli(
    monkeypatch: pytest.MonkeyPatch, tracked_request: str, supplied_id: str | None
) -> None:
    monkeypatch.delenv(CHILD_MARKER, raising=False)
    model = CodexChatModel(settings=DevelopmentSettings(enabled=True), role=Role.PILOT)
    config = {"jobpilot_request_id": supplied_id}
    with (
        patch("workbench.models.codex_process.subprocess.run") as run,
        patch("workbench.models.codex_process.run_execution") as execute,
        set_config_context({"configurable": config}) as context,
        pytest.raises(RuntimeError, match="请求编号"),
    ):
        context.run(model._generate, [HumanMessage(content=tracked_request)])
    run.assert_not_called()
    execute.assert_not_called()


@pytest.mark.parametrize(
    "write,standard", [(False, False), (True, False), (True, True), (False, True)]
)
def test_cancellation_before_any_transport(
    tmp_path: Path, tracked_request: str, write: bool, standard: bool
) -> None:
    from workbench.models import codex_process
    from workbench.workflow.intent.task_state import TaskCancelledError

    call = codex_process.CodexCall(
        settings=DevelopmentSettings(enabled=True, allow_writes=True),
        request_id=tracked_request,
        root=tmp_path,
        role=Role.BACKEND_DEVELOPER,
        phase="task",
        can_write=write,
        standard_tools=standard,
        summarized=False,
    )
    metrics: dict[str, object] = {}
    with (
        patch.object(codex_process, "check_cancellation", side_effect=TaskCancelledError),
        patch.object(codex_process, "run_execution") as execute,
        patch.object(codex_process, "run_metered") as metered,
        patch.object(subprocess, "run") as plain,
        pytest.raises(TaskCancelledError),
    ):
        call.invoke(
            ["fake"],
            prompt="模拟",
            schema_text="{}",
            shared="",
            model=None,
            parts=None,
            metrics=metrics,
        )
    assert not metrics and not execute.called and not metered.called and not plain.called
