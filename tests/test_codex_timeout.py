"""核对分类和只读调用的时限，仅当次获授权的角色改用执行监测。"""

import subprocess
import sys
from unittest.mock import patch

import pytest
from langchain_core.messages import HumanMessage
from langchain_core.runnables.config import set_config_context

from backend.config import DevelopmentSettings
from core.development.codex_model import CHILD_MARKER, CodexChatModel
from core.roles import Role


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
    role: Role | None,
    granted: Role | None,
    allow_writes: bool,
    expected_seconds: int | None,
) -> None:
    settings = DevelopmentSettings(
        enabled=True,
        allow_writes=allow_writes,
        timeout_seconds=45,
        execution_timeout_seconds=900,
        execution_silence_warning_seconds=120,
    )
    model = CodexChatModel(settings=settings, role=role, cache=False)
    with (
        patch("core.development.codex_model.shutil.which", return_value=sys.executable),
        patch("core.development.codex_model.subprocess.run") as run,
        patch("core.development.codex_model.run_execution") as execute,
        set_config_context({"configurable": {"jobpilot_execution_role": granted}}) as context,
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
