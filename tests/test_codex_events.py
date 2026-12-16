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
