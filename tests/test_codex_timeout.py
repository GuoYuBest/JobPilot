"""仅模拟 CLI 超时，核对每次调用实际传给 subprocess.run 的时限。"""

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
        (Role.BACKEND_DEVELOPER, Role.BACKEND_DEVELOPER, True, 900),
    ],
)
def test_timeout_follows_current_write_permission(
    monkeypatch: pytest.MonkeyPatch,
    role: Role | None,
    granted: Role | None,
    allow_writes: bool,
    expected_seconds: int,
) -> None:
    settings = DevelopmentSettings(
        enabled=True, allow_writes=allow_writes, timeout_seconds=45, execution_timeout_seconds=900
    )
    model = CodexChatModel(settings=settings, role=role, cache=False)
    with (
        patch("core.development.codex_model.shutil.which", return_value=sys.executable),
        patch("core.development.codex_model.subprocess.run") as run,
        set_config_context({"configurable": {"jobpilot_execution_role": granted}}) as context,
    ):
        monkeypatch.delenv(CHILD_MARKER, raising=False)
        run.side_effect = subprocess.TimeoutExpired("mock", expected_seconds)
        with pytest.raises(subprocess.TimeoutExpired):
            context.run(model._generate, [HumanMessage(content="模拟请求")])
        run.assert_called_once()
        assert run.call_args.kwargs["timeout"] == expected_seconds
