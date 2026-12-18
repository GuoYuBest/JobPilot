"""校验标准工具的沙箱回执，不执行验证命令或调用模型。"""

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from workbench.tools import agent_tools, read_worker, tool_cache
from workbench.tools.tool_reply import (
    BATCH_LIMIT,
    SEARCH_LIMIT,
    TEXT_LIMIT,
    decode_reply,
    parse_replies,
)


def _parse(raw: bytes, *jobs: dict[str, Any]) -> list[dict[str, Any]]:
    return parse_replies(raw, list(jobs), cacheable=agent_tools._CACHEABLE)


def _stamp() -> dict[str, Any]:
    stamp = tool_cache.make_stamp(["demo.py"], {"demo.py": "f" * 64})
    assert stamp is not None
    return stamp


def test_round_trip_keeps_partial_results_stamps_and_reuse_order() -> None:
    stamp = _stamp()
    catalog = tool_cache.make_stamp(["demo.py"], {})
    entries = [
        {"reply": agent_tools._result(), "stamp": catalog},
        {
            "reply": agent_tools._result("[1 ok]\n一\n[2 error=not_found]", "not_found"),
            "stamp": None,
        },
        {
            "reply": agent_tools._result("x" * (SEARCH_LIMIT + 1), name="search_code"),
            "stamp": stamp,
        },
        {"reply": agent_tools._result("[1 truncated]\n示例")},
        {"reused": True},
    ]
    assert (
        _parse(
            json.dumps(entries, ensure_ascii=False).encode(),
            {"name": "search_files"},
            {"name": "read_batch"},
            {"name": "search_code"},
            {"name": "read_batch"},
            {"name": "read_batch", "stamp": stamp},
        )
        == entries
    )


@pytest.mark.parametrize(
    ("tool", "error", "code"),
    [
        ("run_tests", "check_failed", 0),
        ("run_lint", "check_failed", -1),
        ("check_diff", "check_failed", 2),
        ("git_status", "git_failed", 128),
        ("search_files", "git_failed", None),
        ("type_check", "timeout", None),
    ],
)
def test_failure_with_no_text_is_not_empty(tool: str, error: str, code: int | None) -> None:
    body = decode_reply(tool, agent_tools._result(error=error, exit_code=code))
    assert (body.status, body.text, body.error, body.exit_code) == ("error", "", error, code)


@pytest.mark.parametrize(
    ("tool", "success", "changes"),
    [
        ("run_tests", True, dict(status="empty", text="")),
        ("verify_python", True, dict(text="   ")),
        ("read_batch", True, dict(status="empty")),
        ("read_batch", True, dict(text="")),
        ("read_batch", True, dict(error=None)),
        ("read_batch", True, dict(exit_code=0)),
        ("read_batch", True, dict(text="a" * (BATCH_LIMIT + 1))),
        ("inspect_code", True, dict(text="a" * (BATCH_LIMIT + 1))),
        ("search_code", True, dict(text="a" * (SEARCH_LIMIT + 1))),
        ("git_diff", True, dict(text="a" * (TEXT_LIMIT + 1))),
        ("read_batch", True, dict(text="a" * TEXT_LIMIT, truncated=True)),
        ("read_batch", True, dict(text="… [truncated]")),
        ("read_batch", True, dict(truncated=True)),
        ("read_batch", True, dict(truncated=0)),
        ("read_batch", True, dict(unknown="private")),
        ("read_batch", False, dict()),
        ("read_batch", False, dict(status="error", error="private")),
        ("read_batch", False, dict(status="error", error="not_found", exit_code=None)),
        ("read_batch", False, dict(status="error", error="check_failed", exit_code=1)),
        ("read_batch", False, dict(status="error", error="git_failed", exit_code=1)),
        ("run_lint", False, dict(status="error", error="check_failed", exit_code=0)),
        ("run_tests", False, dict(status="error", error="check_failed", exit_code=True)),
        ("run_tests", False, dict(status="error", error="check_failed")),
        ("run_tests", True, dict(status="error", error="check_failed", exit_code=1)),
    ],
)
def test_reject_inconsistent_nested_status(
    tool: str, success: bool, changes: dict[str, Any]
) -> None:
    data = {"status": "ok", "text": "private", "truncated": False, **changes}
    block = {"type": "inputText", "text": json.dumps(data)}
    with pytest.raises(ValueError, match="^工具回执无效$"):
        decode_reply(tool, {"success": success, "contentItems": [block]})


@pytest.mark.parametrize(
    "payload",
    [
        b"\xff",
        b"[" * 2000,
        b"[]",
        b"[null]",
        b'[{"reply":{}, "reply":{}}]',
        b'[{"reused":false,"reused":true}]',
        b'[{"reused":1}]',
        b'[{"reused":true,"stamp":null}]',
        b'[{"reply":{"success":true,"contentItems":[]}}]',
    ],
)
def test_invalid_batch_is_rejected(payload: bytes) -> None:
    with pytest.raises(ValueError, match="^工具回执无效$"):
        _parse(payload, {"name": "search_code", "stamp": _stamp()})


@pytest.mark.parametrize(
    "changes",
    [
        dict(positions=[False]),
        dict(positions=[]),
        dict(positions=[1, 1]),
        dict(positions=[1, 0]),
        dict(positions=[-1]),
        dict(positions=[10000]),
        dict(positions=list(range(1025))),
        dict(manifest="z" * 64),
        dict(content=""),
        dict(paths=["demo.py"]),
    ],
)
def test_reject_malformed_cache_stamps(changes: dict[str, Any]) -> None:
    stamp = {**_stamp(), **changes}
    entry = {"reply": agent_tools._result("hit"), "stamp": stamp}
    with pytest.raises(ValueError):
        _parse(json.dumps([entry]).encode(), {"name": "read_batch"})
    with pytest.raises(ValueError):
        _parse(b'[{"reused":true}]', {"name": "read_batch", "stamp": stamp})


def test_stamps_require_cacheable_success_and_reuse_requires_a_prior_stamp() -> None:
    with pytest.raises(ValueError):
        _parse(b'[{"reused":true}]', {"name": "read_batch"})
    for name, error in (("read_batch", "read_failed"), ("run_tests", None), ("git_diff", None)):
        entry = {"reply": agent_tools._result("hit", error), "stamp": _stamp()}
        with pytest.raises(ValueError):
            _parse(json.dumps([entry]).encode(), {"name": name})


@pytest.mark.parametrize(
    "observation",
    [
        {"file_reuses": True},
        {"file_reuses": -1},
        {"section_reuses": 1},
        {"file_reuses": 1, "ast_reuses": 2},
        {"manifest_changes": 1},
        {"path": "demo.py"},
    ],
)
def test_reject_unproven_read_counts(observation: dict[str, Any]) -> None:
    entry = {"reply": agent_tools._result("ok"), "stamp": _stamp(), "observation": observation}
    with pytest.raises(ValueError):
        _parse(json.dumps([entry]).encode(), {"name": "read_batch"})


def test_corrupt_second_reply_invalidates_batch_without_retry_or_cache(tmp_path: Path) -> None:
    private = '{"status":"error","status":"ok","text":"private","truncated":false}'
    replies = [
        {"reply": agent_tools._result("hit"), "stamp": _stamp()},
        {"reply": {"success": True, "contentItems": [{"type": "inputText", "text": private}]}},
    ]
    with (
        patch.object(read_worker, "exchange", return_value=json.dumps(replies).encode()) as run,
        patch.object(read_worker, "invalidate") as invalidate,
        tool_cache.tool_session(),
    ):
        results = agent_tools.call_read_batch(
            "codex", tmp_path, [("search_code", {"query": "hit"}), ("git_status", {})]
        )
        run.assert_called_once()
        invalidate.assert_called_once()
        assert results == [agent_tools._result(error="internal_error")] * 2
        assert not tool_cache.current_cache()


def test_zero_exit_failure_only_allowed_in_final_python_plan() -> None:
    reply = agent_tools._result("1 skipped", "check_failed", 0)
    assert decode_reply("verify_python", reply).exit_code == 0
    with pytest.raises(ValueError):
        _parse(json.dumps([{"reply": reply}]).encode(), {"name": "verify_python"})


def test_read_parts_require_complete_verified_text_and_matching_file_digests() -> None:
    arguments = {"items": ["demo.py:1-1", "demo.py:2-2"]}
    job = {"name": "read_batch", "arguments": arguments}
    reply = agent_tools._result("[1 ok]\n1: a\n[2 ok]\n2: b")
    parts = {"lengths": [4, 4], "digests": ["f" * 64]}
    item = {"reply": reply, "stamp": _stamp(), "parts": parts}
    assert _parse(json.dumps([item]).encode(), job) == [item]
    invalid: list[dict[str, Any]] = [
        dict(parts=dict(parts, lengths=[True, 4])),
        dict(parts=dict(parts, lengths=[3, 5])),
        dict(parts=dict(parts, lengths=[4, 5])),
        dict(parts=dict(parts, lengths=[4])),
        dict(parts=dict(parts, digests=["a" * 64])),
        dict(parts=dict(parts, extra="raw")),
        dict(reply=agent_tools._result("[1 truncated]\n1: a\n[2 ok]\n2: b")),
        dict(reply=agent_tools._result("[1 ok]\n[redacted]\n[2 ok]\n2: b")),
        dict(stamp=None),
    ]
    for changes in invalid:
        with pytest.raises(ValueError):
            _parse(json.dumps([dict(item, **changes)]).encode(), job)
    with pytest.raises(ValueError):
        _parse(json.dumps([item]).encode(), dict(job, name="inspect_code"))
