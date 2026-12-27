"""离线核对独占定位评测的 Codex 命令、工具权限和实际读取。"""

import json
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import pytest

from workbench.agents import LEGACY_ROLES, Role
from workbench.logger.codex_events import CodexEvents
from workbench.logger.swe_usage import TurnMeter
from workbench.models.codex_workspace import codex_command, evaluation_workspace
from workbench.models.swe_driver import _Session
from workbench.tools import agent_tools, check_tools, source_tools
from workbench.tools.continuation import read_session
from workbench.tools.evidence_scope import EvidenceScope, use_evidence
from workbench.tools.execution_evidence import collect_evidence
from workbench.tools.tool_reply import decode_reply
from workbench.tools.tool_scope import ToolError


@contextmanager
def _scope(root: Path) -> Iterator[EvidenceScope]:
    with use_evidence(root, "prompt", "prompt") as scope:
        scope.known = frozenset({"sample.py:Visible"})
        yield scope


def test_gate_is_runtime_only_and_roles_keep_original_permissions() -> None:
    with evaluation_workspace("gpt-test", runtime_policy=True) as root:
        default = codex_command("codex", False)[1]
        assert "shell_tool" not in default and "view_image" not in default
        with _scope(root):
            for role in (None, *LEGACY_ROLES):
                writable = role in (
                    Role.BACKEND_DEVELOPER,
                    Role.FRONTEND_DEVELOPER,
                    Role.TEST_ENGINEER,
                )
                command = codex_command("codex", writable)[1]
                command.extend(["--model", "gpt-test", "-"])
                session = _Session(
                    command,
                    root,
                    b"prompt",
                    CodexEvents(role),
                    TurnMeter(),
                    standard_tools=role is not None,
                    runtime_root=root if role else None,
                )
                disabled = {
                    v
                    for k, v in zip(session.args, session.args[1:], strict=False)
                    if k == "--disable"
                }
                assert {"shell_tool", "view_image", "plugins", "multi_agent"} <= disabled
                assert "mcp_servers={}" in session.args and not session.can_filter_search
                expected = {"read_batch", "git_status"} if role else set()
                if role and role != Role.PROJECT_MANAGER:
                    expected.update({"git_diff", "check_diff"})
                if role in (Role.BACKEND_DEVELOPER, Role.TEST_ENGINEER):
                    expected.update({"run_tests", "run_lint", "type_check", "verify_python"})
                assert session.tool_names == expected
            with pytest.raises(ValueError, match="工具或证据"):
                _Session(command, root, b"x", CodexEvents(Role.PROJECT_MANAGER), TurnMeter())
            with pytest.raises(ValueError, match="工具或证据"):
                _Session(
                    [*codex_command("codex", False)[1], "--model", "gpt-test", "-"],
                    root,
                    b"x",
                    CodexEvents(Role.PILOT),
                    TurnMeter(),
                    standard_tools=True,
                    runtime_root=root,
                )
            with pytest.raises(ValueError, match="工具或证据"):
                _Session(
                    [*default, "--model", "gpt-test", "-"],
                    root,
                    b"x",
                    CodexEvents(None),
                    TurnMeter(),
                )
        assert codex_command("codex", False)[1] == default
    with (
        evaluation_workspace("gpt-test") as root,
        _scope(root),
        pytest.raises(ValueError, match="运行策略"),
    ):
        codex_command("codex", False)


def test_session_stops_on_forbidden_native_events() -> None:
    with (
        evaluation_workspace("gpt-test", runtime_policy=True) as root,
        use_evidence(root, "prompt", "prompt"),
    ):
        command = codex_command("codex", False)[1]
        command.extend(["--model", "gpt-test", "-"])
        session = _Session(command, root, b"x", CodexEvents(None), TurnMeter())
        session.thread_id = "t"
        for kind in (
            "commandExecution",
            "webSearch",
            "mcpToolCall",
            "collabAgentToolCall",
            "imageView",
            "dynamicToolCall",
        ):
            params = {"threadId": "t", "turnId": "u", "item": {"type": kind}}
            with pytest.raises(ValueError, match="未授权"):
                session.receive(json.dumps(dict(method="item/started", params=params)).encode())


def test_unregistered_calls_never_start_sandbox(tmp_path: Path) -> None:
    with (
        _scope(tmp_path),
        patch.object(agent_tools, "_sandbox") as sandbox,
        collect_evidence(Role.PROJECT_MANAGER),
    ):
        for name in agent_tools._contracts().keys() - {"read_batch", "git_status"}:
            with pytest.raises(ValueError, match="未获授权"):
                agent_tools.call_tool("codex", tmp_path, True, name, {})
        with pytest.raises(ValueError, match="副本"):
            agent_tools.call_tool("codex", tmp_path.parent, False, "git_status", {})
        with pytest.raises(ValueError, match="副本"):
            agent_tools.recheck_review_batch("codex", tmp_path.parent, (("git_status", {}),))
        sandbox.assert_not_called()


def test_first_denial_per_call_preserves_batch_order_and_hides_input(tmp_path: Path) -> None:
    role = Role.CODE_REVIEWER
    calls: list[tuple[str, object]] = [
        ("read_batch", {"items": items})
        for items in (
            [],
            ["../private.py"],
            ["sample.py:Visible", "miss.py", "sample.py:0-3"],
            ["sample.py#Heading"],
            ["sample.py:01-3"],
            ["sample.py:Missing@6"],
            ["sample.py"],
        )
    ]
    with (
        _scope(tmp_path) as scope,
        patch.object(check_tools, "_changes", return_value=[]),
        patch.object(
            agent_tools, "_sandbox", return_value=[{"reply": agent_tools._result("ok")}]
        ) as sandbox,
        collect_evidence(role),
    ):
        results = agent_tools.call_read_batch("codex", tmp_path, calls)
        assert [decode_reply("read_batch", r).error for r in results] == [
            "invalid_arguments"
        ] * 6 + [None]
        assert "Missing" not in str(results) and "miss.py" not in str(results)
        sandbox.assert_called_once_with(
            "codex", tmp_path, False, [{"name": "read_batch", "arguments": calls[-1][1]}]
        )
        with patch.object(check_tools, "_changes", side_effect=ToolError("git_failed")):
            result = agent_tools.call_tool(
                "codex", tmp_path, False, "read_batch", {"items": ["new.py"]}
            )
        assert decode_reply("read_batch", result).error == "invalid_arguments"
        assert scope.denials == {
            role.value: {
                "invalid_arguments": 1,
                "invalid_item": 1,
                "unlisted_path": 1,
                "unsupported_selector": 1,
                "invalid_range": 1,
                "unlisted_symbol": 1,
                "change_check_failed": 1,
            }
        }


@pytest.mark.parametrize("error", ["timeout", "unavailable", "internal_error"])
@pytest.mark.parametrize("during_git", [True, False])
def test_fatal_gate_error_stops_entire_batch(tmp_path: Path, error: str, during_git: bool) -> None:
    target = check_tools if during_git else source_tools
    method = "_changes" if during_git else "_split_item"
    with (
        _scope(tmp_path) as scope,
        patch.object(target, method, side_effect=ToolError(error, "private")) as check,
        patch.object(agent_tools, "_sandbox") as sandbox,
        collect_evidence(Role.TEST_ENGINEER),
    ):
        calls: list[tuple[str, object]] = [
            ("git_status", {}),
            ("read_batch", {"items": ["new.py"]}),
            ("read_batch", {"items": ["other.py"]}),
        ]
        replies = agent_tools.call_read_batch("codex", tmp_path, calls)
        assert len(replies) == len(calls) and "private" not in str(replies)
        assert decode_reply("read_batch", replies[1]).error == error
        for (name, _), reply in zip(calls, replies, strict=True):
            assert agent_tools.must_stop(name, reply)
        assert not scope.denials
        check.assert_called_once()
        sandbox.assert_not_called()


def test_change_list_is_verified_once_and_expires_after_each_batch(tmp_path: Path) -> None:
    with (
        _scope(tmp_path) as scope,
        patch.object(check_tools, "_changes", side_effect=[["?? new.py"], []]) as changes,
        patch.object(
            agent_tools, "_sandbox", return_value=[{"reply": agent_tools._result("ok")}]
        ) as sandbox,
        collect_evidence(Role.TEST_ENGINEER),
    ):
        calls: list[tuple[str, object]] = [("read_batch", {"items": ["new.py"]})] * 2
        assert all(r["success"] for r in agent_tools.call_read_batch("codex", tmp_path, calls))
        assert not any(r["success"] for r in agent_tools.call_read_batch("codex", tmp_path, calls))
        assert changes.call_count == 2 and sandbox.call_count == 1
        assert scope.denials == {Role.TEST_ENGINEER.value: {"unlisted_path": 2}}


def test_known_items_git_changes_and_role_bound_continuations(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "sample.py").write_text("class Visible:\n    pass\n", encoding="utf8")
    (tmp_path / "README.md").write_text("# Heading\nbody\n", encoding="utf8")
    (tmp_path / "new.py").write_text("class New:\n    pass\n", encoding="utf8")
    with (
        _scope(tmp_path) as scope,
        patch.object(
            agent_tools, "_sandbox", side_effect=lambda _, *args: agent_tools._run_jobs(*args)
        ),
        collect_evidence(Role.TEST_ENGINEER),
        read_session() as reads,
    ):
        items = [
            "sample.py:Visible@1",
            "sample.py:1-2",
            "new.py",
            "new.py:2-2",
            "README.md#Heading",
        ]
        result = agent_tools.call_tool("codex", tmp_path, False, "read_batch", {"items": items})
        assert result["success"] and "class New" in decode_reply("read_batch", result).text
        denied = agent_tools.call_tool(
            "codex", tmp_path, False, "read_batch", {"items": ["new.py:New"]}
        )
        assert not denied["success"]
        digest = sha256((tmp_path / "sample.py").read_text(encoding="utf8").encode()).hexdigest()
        ticket = reads.register(tmp_path, "sample.py", digest, 1, 2)
        assert ticket
        for expected in (None, "invalid_arguments"):
            reply = agent_tools.call_tool(
                "codex", tmp_path, False, "read_batch", {"items": [ticket.id]}
            )
            assert decode_reply("read_batch", reply).error == expected
        stale = reads.register(tmp_path, "sample.py", "0" * 64, 1, 2)
        assert stale
        reply = agent_tools.call_tool("codex", tmp_path, False, "read_batch", {"items": [stale.id]})
        body = decode_reply("read_batch", reply)
        assert body.error == "invalid_arguments" and "原文件已变化" in body.text
        assert scope.denials == {Role.TEST_ENGINEER.value: {"unlisted_symbol": 1}}
