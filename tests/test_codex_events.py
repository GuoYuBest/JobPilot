"""仅使用虚构的 Codex JSONL 事件验证日志字段白名单。"""

import json
import logging
from unittest.mock import patch

import pytest

from workbench.agents import Role
from workbench.logger.codex_events import CodexEvents
from workbench.logger.llm_log import is_event_label
from workbench.logger.tool_names import TOOL_SUBTYPES


def _line(kind: str, **fields: object) -> bytes:
    return json.dumps({"type": kind, **fields}).encode()


def test_standard_tool_names_are_limited_to_the_host() -> None:
    stream = CodexEvents(None)
    with patch("workbench.logger.codex_events.log_event") as log:
        for tool in TOOL_SUBTYPES:
            item = dict(
                type="dynamic_tool_call", tool=tool, namespace="jobpilot", arguments="private"
            )
            stream.handle_line(_line("item.started", item=item))
            assert log.call_args.kwargs["tool_name"] == tool
            assert is_event_label("tool.started", "tool_name", tool, "dynamic_tool_call")
        for fields in (
            {"tool": "run_tests", "namespace": "private"},
            {"tool": "run_tests", "namespace": "jobpilot", "name": "check_diff"},
            {"tool": "private", "namespace": "jobpilot"},
        ):
            stream.handle_line(_line("item.started", item=dict(type="dynamic_tool_call", **fields)))
            assert "tool_name" not in log.call_args.kwargs
        assert "private" not in str(log.call_args_list)


@pytest.mark.parametrize(
    ("name", "status", "result", "failed", "reason"),
    [
        ("search_code", "completed", {"status": "empty"}, False, None),
        ("read_symbol", "completed", {"status": "ok", "data": "access denied"}, False, None),
        (
            "check_path",
            "failed",
            {"status": "error", "error": "invalid_path"},
            True,
            "工具路径无效",
        ),
        (
            "run_tests",
            "completed",
            {"status": "error", "error": "check_failed"},
            True,
            "测试未通过",
        ),
        (
            "run_lint",
            "completed",
            {"status": "error", "error": "check_failed"},
            False,
            "代码检查未通过",
        ),
        ("type_check", "failed", {"status": "error", "error": "timeout"}, False, "执行超时"),
        ("check_diff", "completed", {"status": "error", "error": "private"}, True, "原因未识别"),
        ("read_lines", "completed", {"status": "ok"}, True, "原因未识别"),
        ("read_file", "failed", {"status": "empty"}, False, "原因未识别"),
    ],
)
def test_dynamic_terminal_status_and_redaction(
    name: str, status: str, result: dict[str, str], failed: bool, reason: str | None
) -> None:
    block = {"type": "inputText", "text": json.dumps(dict(result, detail="private"))}
    item = dict(
        type="dynamic_tool_call",
        tool=name,
        namespace="jobpilot",
        arguments="private",
        status=status,
        contentItems=[block],
        success=not failed,
    )
    with patch("workbench.logger.codex_events.log_event") as log:
        CodexEvents(None).handle_line(_line("item.completed", item=item))
        event = "tool.failed" if reason else "tool.completed"
        assert log.call_args.args[0] == event
        assert log.call_args.kwargs["tool_name"] == name
        assert log.call_args.kwargs.get("failure_reason") == reason
        if reason:
            assert is_event_label(event, "failure_reason", reason, "dynamic_tool_call", name)
        assert "private" not in str(log.call_args_list)
    assert not is_event_label("tool.failed", "failure_reason", "工具路径无效", "command_execution")


def test_turn_usage_is_limited_to_known_non_negative_integers() -> None:
    stream = CodexEvents(None)
    with patch("workbench.logger.codex_events.log_event") as log:
        stream.handle_line(_line("thread.started", thread_id="private-session"))
        stream.handle_line(_line("turn.started"))
        for kind in ("agent_message", "reasoning", "unknown"):
            stream.handle_line(_line("item.completed", item={"type": kind, "text": "private"}))
        stream.handle_line(
            _line(
                "turn.completed",
                usage={
                    "input_tokens": 123,
                    "cached_input_tokens": 0,
                    "output_tokens": True,
                    "reasoning_output_tokens": -1,
                    "cache_write_input_tokens": 1.25,
                    "first_input_tokens": 10,
                    "first_cached_input_tokens": 1,
                    "responses": 5,
                    "private": 42,
                },
            )
        )
    assert [call.args[0] for call in log.call_args_list] == [
        "codex.started",
        "turn.started",
        "turn.completed",
    ]
    assert log.call_args.kwargs["input_tokens"] == 123
    assert log.call_args.kwargs["cached_input_tokens"] == 0
    assert {"output_tokens", "reasoning_output_tokens", "cache_write_input_tokens"}.isdisjoint(
        log.call_args.kwargs
    )
    assert {"first_input_tokens", "first_cached_input_tokens", "responses"}.isdisjoint(
        log.call_args.kwargs
    )
    assert "private" not in str(log.call_args_list)


def test_tool_events_include_only_safe_identifiers_and_counts() -> None:
    stream = CodexEvents(Role.BACKEND_DEVELOPER)
    command = {"id": "item_7", "type": "command_execution", "command": "private"}
    with patch("workbench.logger.codex_events.log_event") as log:
        stream.handle_line(_line("item.started", item=command))
        stream.handle_line(
            _line("item.completed", item={**command, "status": "completed", "exit_code": 0})
        )
        stream.handle_line(
            _line(
                "item.completed",
                item={
                    "id": "item_8-private",
                    "type": "file_change",
                    "status": "completed",
                    "changes": [{"path": "private", "kind": "add"}],
                },
            )
        )
    start, end, changed = log.call_args_list
    assert start.args[0] == "tool.started" and start.kwargs["item_id"] == "item_7"
    assert end.args[0] == "tool.completed" and end.kwargs["exit_code"] == 0
    assert end.kwargs["tool"] == "command_execution" and end.kwargs["item_id"] == "item_7"
    assert changed.kwargs["file_count"] == 1 and "item_id" not in changed.kwargs
    assert all(call.kwargs["role"] == "backend_developer" for call in log.call_args_list)
    assert "private" not in str(log.call_args_list)


@pytest.mark.parametrize(
    ("tool", "fields", "expected"),
    [
        ("command_execution", {"command": "git status private-file"}, "git"),
        (
            "command_execution",
            {
                "command": (
                    r'"C:\Program Files\PowerShell\7\pwsh.exe" '
                    '-Command "Get-Content private"'
                )
            },
            "Get-Content",
        ),
        ("command_execution", {"command": "/bin/bash -lc 'uv run private.py'"}, "uv"),
        ("command_execution", {"command": "cmd.exe /d /s /c rg private"}, "rg"),
        ("command_execution", {"command": "/bin/bash -C git private"}, "bash"),
        ("command_execution", {"command": "pwsh /c git private"}, "pwsh"),
        ("command_execution", {"command": 'pwsh -NoProfile -c "private git"'}, "pwsh"),
        ("command_execution", {"command": "pwsh -c 'C:\\private\\git.exe status'"}, "git"),
        ("command_execution", {"command": "private=/private/git rg"}, None),
        ("command_execution", {"command": "https://private.invalid/git"}, None),
        ("command_execution", {"command": "git \x00private"}, None),
        ("command_execution", {"command": "private.exe git status"}, None),
        ("command_execution", {"command": '"private'}, None),
        ("command_execution", {"command": "git " + "x" * 4096}, None),
        ("command_execution", {"command": ["git", "private"]}, None),
        ("mcp_tool_call", {"tool": "read_file", "server": "private"}, "read_file"),
        ("dynamic_tool_call", {"name": "apply_patch"}, "apply_patch"),
        ("dynamic_tool_call", {"tool_name": "exec_command"}, "exec_command"),
        ("mcp_tool_call", {"tool": "read_file", "name": "search_files"}, None),
        ("collab_tool_call", {"tool": "spawn_agent"}, "spawn_agent"),
        ("tool_call", {"tool": "private_credential"}, None),
        ("mcp_tool_call", {"tool": "read_file\nprivate"}, None),
        ("mcp_tool_call", {"tool": {"name": "read_file"}}, None),
        ("file_change", {"changes": [{"path": "private"}]}, None),
        ("web_search", {"query": "private", "name": "read_file"}, None),
    ],
)
def test_tool_name_requires_an_allowlisted_program_or_explicit_tool(
    tool: str, fields: dict[str, object], expected: str | None
) -> None:
    item = {"type": tool, **fields, "arguments": "private", "error": "private"}
    with patch("workbench.logger.codex_events.log_event") as log:
        stream = CodexEvents(None)
        stream.handle_line(_line("item.started", item=item))
        stream.handle_line(_line("item.completed", item=item))
    start, end = log.call_args_list
    assert start.args[0] == "tool.started" and end.args[0] == "tool.failed"
    assert start.kwargs.get("tool_name") == end.kwargs.get("tool_name") == expected
    assert "private" not in str(log.call_args_list)


@pytest.mark.parametrize(
    ("command", "action"),
    [
        (
            r'"C:\Program Files\PowerShell\7\pwsh.exe" -NoProfile -Command '
            '"$OutputEncoding = [System.Text.UTF8Encoding]::new($false); '
            'uv run --locked python -m pytest private"',
            "uv run python -m pytest",
        ),
        (
            r"C:\Program Files\PowerShell\7\pwsh.exe -Command "
            """'$env:PRIVATE="git"; $data = Get-Content private; git -C private status'""",
            "Get-Content、git status",
        ),
        (
            "pwsh -c 'git status; rg private; git status; git log; git show'",
            "git status、rg、git log",
        ),
        ("pwsh -c 'npm --prefix private run build'", "npm run build"),
        ("pwsh -Command \"npm --prefix 'private path' run check\"", "npm run check"),
        ("cmd /c npm --prefix private test", "npm test"),
        (
            "bash -lc 'uv run --locked ruff check . && uv run mypy'",
            "uv run ruff check、uv run mypy",
        ),
        ("pwsh -c \"@'\nprint('private'); git status\n'@ | uv run python -\"", "uv run python"),
        ("pwsh -c 'Write-Output \"private; git log\"'", None),
        (r'pwsh -Command "python -c \"print(1); git status; rg private\""', "python"),
        (r'pwsh -Command "rg -n \"(git|git push|python|rg)\" core"', "rg"),
        ("pwsh -c 'private git status'", None),
        ("pwsh -c 'git status", None),
        ("pwsh -Command 'git private status'", "git"),
        ("rg 'private; git status' .", "rg"),
    ],
)
def test_command_actions_keep_only_known_operations(command: str, action: str | None) -> None:
    item = {"type": "command_execution", "id": "item_8", "command": command}
    with patch("workbench.logger.codex_events.log_event") as log:
        stream = CodexEvents(None)
        stream.handle_line(_line("item.started", item=item))
        stream.handle_line(_line("item.completed", item={**item, "status": "completed"}))
    assert len(log.call_args_list) == 2
    for call in log.call_args_list:
        assert call.kwargs.get("tool_action") == action
        if action:
            assert call.kwargs["tool_name"] == action.split("、")[0].split()[0]
        assert "failure_reason" not in call.kwargs
    assert "private" not in str(log.call_args_list).lower()


@pytest.mark.parametrize(
    ("details", "reason"),
    [
        (
            {"aggregated_output": "PermissionError: [Errno 13] Permission denied: private"},
            "权限不足",
        ),
        ({"stderr": "拒绝访问 private"}, "权限不足"),
        ({"error": {"code": "EACCES", "message": "private"}}, "权限不足"),
        ({"error": {"message": "CommandNotFoundException: private"}}, "未找到命令"),
        ({"aggregated_output": "Get-Content: Cannot find path 'private'"}, "文件或路径不存在"),
        ({"stderr": "找不到路径 private"}, "文件或路径不存在"),
        ({"error": "command timed out after 1000ms"}, "执行超时"),
        ({"aggregated_output": "ModuleNotFoundError: No module named 'private'"}, "缺少依赖"),
        ({"aggregated_output": "ParserError: private"}, "语法错误"),
        ({"error": {"message": "Connection refused: private"}}, "连接失败"),
        ({"aggregated_output": "private\n===== 2 failed, 1 passed in 2s ====="}, "测试未通过"),
        (
            {
                "aggregated_output": "FAILED tests/test_file.py::test_permission_denied\n"
                "1 failed in 0.01s"
            },
            "测试未通过",
        ),
        (
            {
                "aggregated_output": "FAILED tests/test_file.py::test_filenotfounderror\n"
                "1 failed in 0.01s"
            },
            "测试未通过",
        ),
        ({"aggregated_output": "test_permission_denied test_filenotfounderror"}, "原因未识别"),
        ({"aggregated_output": "private\nFound 1 error."}, "代码检查未通过"),
        (
            {
                "command": "pwsh -Command 'git diff --check'",
                "aggregated_output": "private.py:88: trailing whitespace.\r\n+private\r\n",
                "exit_code": 1,
            },
            "代码检查未通过",
        ),
        (
            {
                "command": "git diff --cached --check",
                "stderr": "private file:2: trailing whitespace, space before tab in indent.",
            },
            "代码检查未通过",
        ),
        (
            {
                "command": "git diff --check",
                "aggregated_output": "private:3: new blank line at EOF.",
            },
            "代码检查未通过",
        ),
        (
            {"command": "git diff --check", "aggregated_output": "private trailing whitespace."},
            "原因未识别",
        ),
        (
            {"command": "git diff", "aggregated_output": "private.py:88: trailing whitespace."},
            "原因未识别",
        ),
        ({"command": "git diff --check", "exit_code": 1}, "原因未识别"),
        ({"type": "file_change", "error": "Failed to apply patch to private"}, "补丁应用失败"),
        ({"type": "mcp_tool_call", "error": {"code": "ETIMEDOUT"}}, "执行超时"),
        ({"status": "interrupted", "error": "permission denied"}, "调用已中断"),
        ({"aggregated_output": "private", "command": "rg 'permission denied'"}, "原因未识别"),
        ({"error": {"message": ["private"]}, "stderr": False}, "原因未识别"),
        ({"exit_code": 1, "status": "completed"}, "原因未识别"),
        (
            {"command": "rg -n -F -- 'private' core", "exit_code": 1, "aggregated_output": ""},
            "检索无匹配",
        ),
        (
            {
                "command": "pwsh -Command 'rg private tests'",
                "exit_code": 1,
                "aggregated_output": "",
            },
            "检索无匹配",
        ),
        ({"command": "rg private", "exit_code": 1}, "原因未识别"),
        ({"command": "rg private", "exit_code": 2, "aggregated_output": ""}, "原因未识别"),
        (
            {"command": "rg private; git status", "exit_code": 1, "aggregated_output": ""},
            "原因未识别",
        ),
        ({"command": "rg private | python", "exit_code": 1, "aggregated_output": ""}, "原因未识别"),
        (
            {"command": "rg private", "exit_code": 1, "aggregated_output": "", "stderr": "EACCES"},
            "权限不足",
        ),
    ],
)
def test_failure_reasons_are_classified_without_forwarding_tool_text(
    details: dict[str, object], reason: str
) -> None:
    item = {"type": "command_execution", "id": "item_5", "status": "failed", **details}
    with patch("workbench.logger.codex_events.log_event") as log:
        stream = CodexEvents(None)
        stream.handle_line(_line("item.started", item=item))
        stream.handle_line(_line("item.completed", item=item))
    start, end = log.call_args_list
    assert "failure_reason" not in start.kwargs
    assert end.args[0] == "tool.failed" and end.kwargs["failure_reason"] == reason
    assert end.kwargs["level"] == logging.ERROR
    assert not stream.has_failed
    assert "private" not in str(log.call_args_list)


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        ({"type": "command_execution", "status": "completed", "exit_code": 1}, "tool.failed"),
        ({"type": "mcp_tool_call", "status": "failed", "error": "private"}, "tool.failed"),
        ({"type": "file_change", "status": "failed"}, "tool.failed"),
        (
            {"type": "command_execution", "status": "completed", "exit_code": False},
            "tool.unconfirmed",
        ),
        ({"type": "web_search", "query": "private"}, "tool.unconfirmed"),
        ({"type": "tool_call", "tool": "private", "status": "unknown"}, "tool.unconfirmed"),
    ],
)
def test_terminal_event_alone_cannot_confirm_tool_success(
    item: dict[str, object], expected: str
) -> None:
    with patch("workbench.logger.codex_events.log_event") as log:
        CodexEvents(None).handle_line(_line("item.completed", item=item))
    log.assert_called_once()
    assert log.call_args.args[0] == expected
    if expected == "tool.failed":
        assert log.call_args.kwargs["level"] == logging.ERROR
    assert "private" not in str(log.call_args)


def test_bad_lines_warn_once_then_continue_without_leaking_error_messages() -> None:
    stream = CodexEvents(None)
    with patch("workbench.logger.codex_events.log_event") as log:
        for line in (b"\xffprivate", b"[]", b"[" * 2000, _line("item.started", item={"type": []})):
            stream.handle_line(line)
        stream.handle_line(_line("turn.failed", error={"message": "private"}))
    warning, failure = log.call_args_list
    assert warning.args[0] == "stream.warning" and warning.kwargs["level"] == logging.WARNING
    assert failure.args[0] == "turn.failed" and failure.kwargs["level"] == logging.ERROR
    assert "private" not in str(log.call_args_list)
