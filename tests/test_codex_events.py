"""仅使用虚构的 Codex JSONL 事件验证日志字段白名单。"""

import json
import logging
from unittest.mock import patch

import pytest

from core.logger.codex_events import CodexEvents
from core.roles import Role


def _line(kind: str, **fields: object) -> bytes:
    return json.dumps({"type": kind, **fields}).encode()


def test_turn_usage_is_limited_to_known_non_negative_integers() -> None:
    stream = CodexEvents(None)
    with patch("core.logger.codex_events.log_event") as log:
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
    assert "private" not in str(log.call_args_list)


def test_tool_events_include_only_safe_identifiers_and_counts() -> None:
    stream = CodexEvents(Role.BACKEND_DEVELOPER)
    command = {"id": "item_7", "type": "command_execution", "command": "private"}
    with patch("core.logger.codex_events.log_event") as log:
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
    with patch("core.logger.codex_events.log_event") as log:
        stream = CodexEvents(None)
        stream.handle_line(_line("item.started", item=item))
        stream.handle_line(_line("item.completed", item=item))
    start, end = log.call_args_list
    assert start.args[0] == "tool.started" and end.args[0] == "tool.failed"
    assert start.kwargs.get("tool_name") == end.kwargs.get("tool_name") == expected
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
    with patch("core.logger.codex_events.log_event") as log:
        CodexEvents(None).handle_line(_line("item.completed", item=item))
    log.assert_called_once()
    assert log.call_args.args[0] == expected
    if expected == "tool.failed":
        assert log.call_args.kwargs["level"] == logging.ERROR
    assert "private" not in str(log.call_args)


def test_bad_lines_warn_once_then_continue_without_leaking_error_messages() -> None:
    stream = CodexEvents(None)
    with patch("core.logger.codex_events.log_event") as log:
        for line in (b"\xffprivate", b"[]", b"[" * 2000, _line("item.started", item={"type": []})):
            stream.handle_line(line)
        stream.handle_line(_line("turn.failed", error={"message": "private"}))
    warning, failure = log.call_args_list
    assert warning.args[0] == "stream.warning" and warning.kwargs["level"] == logging.WARNING
    assert failure.args[0] == "turn.failed" and failure.kwargs["level"] == logging.ERROR
    assert "private" not in str(log.call_args_list)
