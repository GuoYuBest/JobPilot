"""验证独立的最小对话入口，不启动真实模型。"""

import io
import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from test_development import (
    _AUDIT,
    _BACKEND_TASK,
    _DOCUMENT,
    _PASSED,
    _assert_permissions,
    _completed,
    _development_plan,
    _set_replies,
)
from test_development import cli as cli

from backend.config import get_development_settings
from workbench.agents import Role
from workbench.monitor.backend.event_feed import iter_history
from workbench.workflow.__main__ import main
from workbench.workflow.delivery_monitor import DeliveryMonitor
from workbench.workflow.entry import get_development_task


def _invoke(
    monkeypatch: pytest.MonkeyPatch, *, execute: bool = True, mode: str = "--simple-chat"
) -> int:
    monkeypatch.setattr(
        sys, "argv", ["workbench.workflow", mode, *(["--execute"] if execute else [])]
    )
    stdin = json.dumps({"text": "补充岗位筛选接口，不改动存储。"}, ensure_ascii=False).encode()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin)))
    return main()


def _manager_plan() -> dict[str, object]:
    return {
        "intent": "execution",
        "message": "补充筛选并核对兼容性",
        "analysis": _DOCUMENT,
        "breakdown": json.loads(_development_plan(_BACKEND_TASK)),
    }


def test_simple_chat_runs_one_manager_then_native_roles(
    cli: Mock, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    _set_replies(
        cli,
        json.dumps(_manager_plan()),
        _completed("筛选接口已完成"),
        _PASSED,
        _AUDIT,
    )
    assert _invoke(monkeypatch) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "routed"
    assert result["roles"] == [Role.BACKEND_DEVELOPER, Role.TEST_ENGINEER]
    task = get_development_task(result["request_id"])
    assert task is not None
    assert task.state.status == "completed"
    assert [(run.role, run.phase) for run in task.state.dispatch_runs] == [
        (Role.PROJECT_MANAGER, "document"),
        (Role.BACKEND_DEVELOPER, "task"),
        (Role.TEST_ENGINEER, "test"),
        (Role.CODE_REVIEWER, "review"),
    ]
    monitor = DeliveryMonitor()
    for event in iter_history(tmp_path):
        if event and event.request_id == task.request_id:
            monitor.add(event)
    assert monitor.matches(task.state)
    prompts = [call.kwargs["input"].decode() for call in cli.call_args_list]
    assert "一次返回 JSON" in prompts[0]
    assert "仅做软件开发意图识别" not in "".join(prompts)
    _assert_permissions(cli, ["read-only", "workspace-write", "workspace-write", "read-only"])


@pytest.mark.parametrize("failure", ["coverage", "role", "format"])
def test_invalid_simple_chat_plan_does_not_start_workers(
    cli: Mock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
) -> None:
    partial = _manager_plan()
    if failure == "role":
        partial["breakdown"] = json.loads(
            _development_plan({**_BACKEND_TASK, "role": "project_manager"})
        )
    elif failure == "coverage":
        partial["breakdown"] = json.loads(_development_plan(_BACKEND_TASK, case_count=2))
    _set_replies(cli, "{" if failure == "format" else json.dumps(partial))
    assert _invoke(monkeypatch) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "error"
    assert result.get("breakdown") is None
    task = get_development_task(result["request_id"])
    assert task is not None and task.state.stop_reason == "invalid_receipt"
    assert [run.role for run in task.state.dispatch_runs] == [Role.PROJECT_MANAGER]
    assert not task.state.reports
    cli.assert_called_once()
    _assert_permissions(cli, ["read-only"])


@pytest.mark.parametrize("intent", ["clarify", "unsupported", "discussion"])
def test_simple_chat_manager_can_answer_without_dispatching(
    cli: Mock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    intent: str,
) -> None:
    _set_replies(
        cli,
        json.dumps(
            {"intent": intent, "message": "请核对范围", "analysis": None, "breakdown": None}
        ),
    )
    assert _invoke(monkeypatch) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["intent"] == intent
    assert result["message"].endswith("请核对范围")
    cli.assert_called_once()
    _assert_permissions(cli, ["read-only"])


def test_simple_chat_without_execute_only_discusses(
    cli: Mock, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _set_replies(cli, "可以先核对接口。")
    assert _invoke(monkeypatch, execute=False) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["intent"] == "discussion"
    cli.assert_called_once()
    _assert_permissions(cli, ["read-only"])


def test_simple_chat_does_not_override_disabled_workspace_write(
    cli: Mock, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = get_development_settings().model_copy(update={"allow_writes": False})
    monkeypatch.setattr("backend.config._development", settings)
    assert _invoke(monkeypatch) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "unavailable"
    cli.assert_not_called()
