"""Gemma 角色工具的授权、监测和回执。仅模拟本机沙箱。"""

import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from workbench.agents import Role
from workbench.tools import agent_tools, gemma_tools
from workbench.tools.gemma_tools import GemmaTools
from workbench.tools.tool_reply import BATCH_LIMIT, TEXT_LIMIT
from workbench.workflow.intent.task_state import MonitoringInterruptedError, TaskCancelledError

_READ = {"inspect_code", "read_batch", "search_code", "git_status"}
_DIFF = {"git_diff", "check_diff"}
_VERIFY = {"run_tests", "verify_python"}


@pytest.mark.parametrize("role", list(Role))
@pytest.mark.parametrize("can_verify", [False, True])
def test_catalog_never_expands_role_permissions(
    tmp_path: Path, role: Role, can_verify: bool
) -> None:
    tools = GemmaTools(
        "mock",
        tmp_path,
        role,
        test_targets=("tests/test_example.py",) if can_verify else (),
        guard=Mock(),
    )
    if role is Role.PILOT:
        expected: set[str] = set()
    elif role is Role.PROJECT_MANAGER:
        expected = _READ
    else:
        expected = _READ | _DIFF
    if can_verify and role is Role.TEST_ENGINEER:
        expected = expected | {"run_tests"}
    assert set(tools.names) == expected
    assert ("read_batch(items)" in tools.catalog) is bool(expected)
    assert ("inspect_code(query,items," in tools.catalog) is bool(expected)
    assert "verify_python" not in tools.catalog
    with patch.object(agent_tools, "call_tool") as invoke:
        for name in (_READ | _VERIFY | _DIFF | {"shell", "file_change", "role_action"}) - expected:
            with pytest.raises(ValueError, match="未授权"):
                tools.invoke(name, {})
    invoke.assert_not_called()
    assert not tools.has_verified


@pytest.fixture
def tools(tmp_path: Path) -> GemmaTools:
    return GemmaTools(
        "mock", tmp_path, Role.TEST_ENGINEER, test_targets=("tests/test_example.py",), guard=Mock()
    )


def test_model_receives_bounded_redacted_result_and_distinct_statuses(tools: GemmaTools) -> None:
    replies = [
        [
            {
                "reply": agent_tools._result(
                    "secret = private_value\n" + "sample" * 1400, name="read_batch"
                )
            }
        ],
        [{"reply": agent_tools._result()}],
    ]
    with (
        patch.object(gemma_tools, "log_event") as log,
        patch.object(agent_tools, "_sandbox", side_effect=replies) as sandbox,
    ):
        body = json.loads(tools.invoke("read_batch", {"items": ["sample.py"]}))
        assert body["status"] == "ok" and body["truncated"]
        assert len(body["text"]) == BATCH_LIMIT and "private_value" not in body["text"]
        assert json.loads(tools.invoke("search_code", {"query": "sample"}))["status"] == "empty"
        failed = json.loads(tools.invoke("git_status", {"command": "sample"}))
        assert failed["status"] == "error" and failed["error"] == "invalid_arguments"
        assert sandbox.call_count == 2 and all(not c.args[2] for c in sandbox.call_args_list)
    assert not tools.has_verified
    records = log.call_args_list
    assert [c.args[0] for c in records] == ["tool.started", "tool.completed"] * 2 + [
        "tool.started",
        "tool.failed",
    ]
    assert records[-1].kwargs["failure_reason"] == "工具参数无效"
    for start, end in zip(records[::2], records[1::2], strict=True):
        assert start.kwargs["item_id"] == end.kwargs["item_id"]
        assert end.kwargs["role"] is Role.TEST_ENGINEER and end.kwargs["elapsed_ms"] >= 0
    assert "sample" not in str(records) and "private_value" not in str(records)


def test_verification_requires_complete_current_result(tools: GemmaTools) -> None:
    failure = [{"reply": agent_tools._result("1 failed", "check_failed", 1)}]
    with (
        patch.object(
            agent_tools, "_sandbox", side_effect=[[{"reply": agent_tools._result("ok")}], failure]
        ) as sandbox,
        patch.object(gemma_tools, "log_event") as log,
    ):
        assert tools.invoke("check_diff", {}) and not tools.has_verified
        failure_body = json.loads(tools.invoke("run_tests", {"path": "tests/test_example.py"}))
        assert failure_body["error"] == "check_failed" and not tools.has_verified
    assert [c.args[2] for c in sandbox.call_args_list] == [False, True]
    assert log.call_args.kwargs["failure_reason"] == "测试未通过"


@pytest.mark.parametrize("code", ["timeout", "unavailable", "internal_error", "output_limit", ""])
def test_unknown_or_damaged_result_stops_once(tools: GemmaTools, code: str) -> None:
    reply = agent_tools._result(error=code) if code else {"success": True}
    with (
        patch.object(agent_tools, "_sandbox", return_value=[{"reply": reply}]) as sandbox,
        patch.object(gemma_tools, "log_event") as log,
        pytest.raises(MonitoringInterruptedError),
    ):
        tools.invoke("run_tests", {"path": "tests/test_example.py"})
    sandbox.assert_called_once()
    assert not tools.has_verified and log.call_args.args[0] == "tool.unconfirmed"


@pytest.mark.parametrize("text", ["secret = synthetic", "result" * TEXT_LIMIT])
def test_unmasked_or_truncated_check_is_not_evidence(tools: GemmaTools, text: str) -> None:
    reply = agent_tools._result(text)
    if "secret" in text:
        reply = {
            "success": True,
            "contentItems": [
                {
                    "type": "inputText",
                    "text": json.dumps({"status": "ok", "text": text, "truncated": False}),
                }
            ],
        }
    with (
        patch.object(agent_tools, "call_tool", return_value=reply),
        patch.object(gemma_tools, "log_event") as log,
        pytest.raises(MonitoringInterruptedError),
    ):
        tools.invoke("run_tests", {"path": "tests/test_example.py"})
    assert not tools.has_verified and "synthetic" not in str(log.call_args_list)


def test_cancellation_cannot_mask_unknown_tool_result(tmp_path: Path) -> None:
    guard = Mock(side_effect=[None, None, TaskCancelledError()])
    tools = GemmaTools(
        "mock", tmp_path, Role.TEST_ENGINEER, test_targets=("tests/test_example.py",), guard=guard
    )
    with (
        patch.object(agent_tools, "call_tool", return_value=agent_tools._result(error="timeout")),
        patch.object(gemma_tools, "log_event") as log,
        pytest.raises(MonitoringInterruptedError),
    ):
        tools.invoke("run_tests", {"path": "tests/test_example.py"})
    assert not tools.has_verified and log.call_args.args[0] == "tool.unconfirmed"


@pytest.mark.parametrize("before", [False, True])
def test_guard_failure_does_not_publish_success(tmp_path: Path, before: bool) -> None:
    def guard() -> None:
        if before or sandbox.called:
            raise MonitoringInterruptedError("模拟中断")

    tools = GemmaTools(
        "mock", tmp_path, Role.TEST_ENGINEER, test_targets=("tests/test_example.py",), guard=guard
    )
    with (
        patch.object(
            agent_tools, "_sandbox", return_value=[{"reply": agent_tools._result("1 passed")}]
        ) as sandbox,
        patch.object(gemma_tools, "log_event") as log,
        pytest.raises(MonitoringInterruptedError),
    ):
        tools.invoke("run_tests", {"path": "tests/test_example.py"})
    assert sandbox.call_count == (0 if before else 1)
    assert not tools.has_verified and all(c.args[0] != "tool.completed" for c in log.call_args_list)
