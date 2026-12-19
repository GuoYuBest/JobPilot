"""核对分类和只读调用的时限，仅当次获授权的角色改用执行监测。"""

import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
from langchain_core.messages import HumanMessage
from langchain_core.runnables.config import set_config_context

from backend.config import DevelopmentLogSettings, DevelopmentSettings
from workbench.agents import Role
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


@pytest.mark.parametrize(
    ("role", "granted", "allow_writes", "expected_seconds"),
    [
        (None, None, True, 45),
        (Role.BACKEND_DEVELOPER, None, True, 45),
        (Role.BACKEND_DEVELOPER, Role.TEST_ENGINEER, True, 45),
        (Role.CODE_REVIEWER, Role.CODE_REVIEWER, True, 45),
        (Role.BACKEND_DEVELOPER, Role.BACKEND_DEVELOPER, False, 45),
        (Role.BACKEND_DEVELOPER, Role.BACKEND_DEVELOPER, True, None),
    ],
)
def test_timeout_follows_current_write_permission(
    monkeypatch: pytest.MonkeyPatch,
    tracked_request: str,
    role: Role | None,
    granted: Role | None,
    allow_writes: bool,
    expected_seconds: int | None,
) -> None:
    settings = DevelopmentSettings(
        enabled=True,
        allow_writes=allow_writes,
        timeout_seconds=45,
        execution_silence_warning_seconds=120,
    )
    model = CodexChatModel(settings=settings, role=role, cache=False)
    with (
        patch("workbench.models.codex_workspace.shutil.which", return_value=sys.executable),
        patch("workbench.models.codex_process.subprocess.run") as run,
        patch("workbench.models.codex_process.run_execution") as execute,
        set_config_context(
            {
                "configurable": {
                    "jobpilot_execution_role": granted,
                    "jobpilot_request_id": tracked_request,
                }
            }
        ) as context,
    ):
        monkeypatch.delenv(CHILD_MARKER, raising=False)
        if expected_seconds is None:
            execute.side_effect = RuntimeError("模拟失败")
            with pytest.raises(RuntimeError, match="模拟失败"):
                context.run(model._generate, [HumanMessage(content="模拟请求")])
            run.assert_not_called()
            execute.assert_called_once()
            assert execute.call_args.kwargs["warning_seconds"] == 120
            assert "timeout" not in execute.call_args.kwargs
            return
        run.side_effect = subprocess.TimeoutExpired("mock", expected_seconds)
        with pytest.raises(subprocess.TimeoutExpired):
            context.run(model._generate, [HumanMessage(content="模拟请求")])
        run.assert_called_once()
        execute.assert_not_called()
        assert run.call_args.kwargs["timeout"] == expected_seconds


@pytest.mark.parametrize("supplied_id", [None, "-", "different"])
def test_role_grant_without_matching_request_cannot_launch_cli(
    monkeypatch: pytest.MonkeyPatch, tracked_request: str, supplied_id: str | None
) -> None:
    monkeypatch.delenv(CHILD_MARKER, raising=False)
    role = Role.BACKEND_DEVELOPER
    model = CodexChatModel(settings=DevelopmentSettings(enabled=True, allow_writes=True), role=role)
    config = {"jobpilot_execution_role": role, "jobpilot_request_id": supplied_id}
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
            effort=None,
            parts=None,
            metrics=metrics,
        )
    assert not metrics and not execute.called and not metered.called and not plain.called
