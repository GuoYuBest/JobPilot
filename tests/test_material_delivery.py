"""在模拟 App Server 中核对最终交付、同参重查和原件证据。"""

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest
from test_swe_driver import _invoke_once, _reader, _start_reader

from backend.config import GemmaStages
from workbench.agents import Role
from workbench.logger import request_context
from workbench.logger.codex_events import CodexEvents
from workbench.logger.swe_tools import estimate_output_tokens
from workbench.logger.swe_usage import TurnMeter
from workbench.models import material_selection, query_features, swe_driver
from workbench.models.codex_workspace import codex_command, evaluation_workspace
from workbench.tools import agent_tools
from workbench.tools.execution_evidence import collect_evidence
from workbench.tools.material_delivery import compact_reply
from workbench.tools.tool_reply import decode_reply
from workbench.workflow.intent.task_state import (
    MonitoringInterruptedError,
    TaskCancelledError,
    UnconfirmedResultError,
)

_PATH = "workbench/tools/demo.py"
_LINES = "\n".join(f"{i}: item_{i} = calculate({i})" for i in range(1, 101))
_READ = "[1 ok]\n" + _LINES
_ARGS = {"items": [_PATH + ":1-100"]}
_TESTS = [f"tests/test_data_{i}.py::test_recalculation" for i in range(6)]
_COUNT = ", ".join(_TESTS) + ": 6 passed"
_HEADER = (
    f"[git_status]\n M {_PATH}\n[git_diff]\ndiff --git a/{_PATH} b/{_PATH}\n"
    f"--- a/{_PATH}\n+++ b/{_PATH}\n@@ -5,5 +5,5 @@"
)
_DIFF = _HEADER + "\n " + "a" * 110 + "\n-old\n+new\n " + "b" * 110 + "\n"


@pytest.fixture
def gemma() -> Iterator[Mock]:
    with (
        request_context(),
        material_selection.use_gemma_material(True),
        patch.object(query_features, "_invoke_gemma", return_value="[1]") as model,
        patch.object(material_selection, "log_event"),
        patch.object(swe_driver, "is_request_tracked", return_value=True),
        patch.object(swe_driver, "check_cancellation"),
    ):
        yield model


@pytest.mark.parametrize("enabled", [True, False])
def test_tool_compaction_uses_only_g(gemma: Mock, enabled: bool) -> None:
    selected = GemmaStages.all_disabled() if enabled else GemmaStages.all_enabled()
    stages = selected.model_copy(update={"g": enabled})
    first = agent_tools._result(_READ, name="read_batch")
    with (
        evaluation_workspace("gpt-test") as root,
        patch.object(agent_tools, "call_read_batch", return_value=[first]),
        material_selection.use_gemma_material(True, stages),
    ):
        reader = _reader(root, Role.BACKEND_DEVELOPER, evaluation=False)
        reply = _invoke_once(reader, "read_batch", dict(_ARGS))
    assert decode_reply("read_batch", reply).truncated == enabled
    assert gemma.call_count == int(enabled)


@pytest.mark.parametrize("name", ["read_batch", "inspect_code"])
@pytest.mark.parametrize(("variable", "saving"), [("value", 31), ("item_name", 32)])
def test_read_savings_use_serialized_reply_and_only_confirm_adopted_edits(
    gemma: Mock, name: str, variable: str, saving: int
) -> None:
    gemma.return_value = "[]"
    args: dict[str, object] = {"items": [_PATH]}
    search = name == "inspect_code"
    if search:
        args["query"] = "find_me"
    prefix = "[1 ok]\nfind_me\n[2" if search else "[1"
    middle = f"{variable} = 23\n" + "x = 23\n" * 20
    original: dict[str, Any] = agent_tools._result(
        f"{prefix} ok]\nfirst = 1\n{middle}last = 0", name=name
    )
    shorter: dict[str, Any] = agent_tools._result(
        f"{prefix} truncated]\nfirst = 1\n"
        "… [truncated] Gemma 省略21行，必要时用相同参数重查当前原文\nlast = 0",
        name=name,
    )
    # JSON 转义的换行也计入回执，若只估正文，两例都会落在阈值以下。
    before, after = (
        estimate_output_tokens(reply["contentItems"][0]["text"]) for reply in (original, shorter)
    )
    assert before - after == saving
    with (
        evaluation_workspace("gpt-test") as root,
        patch.object(agent_tools, "call_read_batch", side_effect=lambda *_: [original]),
        patch.object(material_selection, "record_delivery") as delivered,
    ):
        session = _reader(root, Role.BACKEND_DEVELOPER, evaluation=False)
        assert _invoke_once(session, name, args) == (shorter if saving == 32 else original)
        assert _invoke_once(session, name, args) == original
    assert delivered.call_count == int(saving == 32)
    assert gemma.call_count == (1 if saving == 32 else 2)


def test_read_selection_error_still_stops_before_savings_check(gemma: Mock) -> None:
    gemma.return_value = "[2]"
    raw = agent_tools._result("[1 ok]\nfirst = 1\n" + "x = 23\n" * 21 + "last = 0")
    with pytest.raises(UnconfirmedResultError):
        compact_reply(Path.cwd(), "read_batch", {"items": [_PATH]}, raw, Mock())
    gemma.assert_called_once()


@pytest.mark.parametrize("numbered", [True, False])
def test_empty_selection_keeps_conditions_exits_and_neighbors(gemma: Mock, numbered: bool) -> None:
    gemma.return_value = "[]"
    lines = ["def validate(amount):", *["    log_progress('processing')" for _ in range(80)]]
    lines[23:32] = [
        "    before = amount",
        "    if (",
        "        amount < 0",
        "        or amount > 30",
        "        or amount != before",
        "    ):",
        "        raise ValueError('invalid')",
        "    after = amount",
        "    assert after == amount",
    ]
    lines.append("    return amount")
    if numbered:
        lines = [f"{i}: {row}" for i, row in enumerate(lines, 1)]
    raw = agent_tools._result("[1 ok]\n" + "\n".join(lines), name="read_batch")
    args = {"items": [_PATH + (":1-82" if numbered else "")]}
    result = compact_reply(Path.cwd(), "read_batch", args, raw, Mock())
    body = decode_reply("read_batch", result)
    assert body.truncated and body.text.startswith("[1 truncated]\n" + lines[0])
    assert "\n".join(lines[23:32]) in body.text and body.text.endswith(lines[-1])
    assert body.text.count("… [truncated]") == 2 and "invalid" not in gemma.call_args.args[1]
    gemma.assert_called_once()


@pytest.mark.parametrize("name", ["read_batch", "inspect_code"])
def test_same_request_reads_current_original_and_preserves_other_sections(
    gemma: Mock, name: str
) -> None:
    search = name == "inspect_code"
    section = 1 + int(search)
    header = "[1 ok]\nworkbench/tools/demo.py:7: find_me\n" if search else ""
    args: dict[str, object] = {"items": [*_ARGS["items"], "README.md#标题"]}
    if search:
        args["query"] = "find_me"
    tail = f"\n[{section + 1} ok]\n1: # 标题\n2: 保留文档"
    raw = header + f"[{section} ok]\n" + _LINES + tail
    first = agent_tools._result(raw, name=name)
    changed = agent_tools._result(raw.replace("calculate", "current"), name=name)
    with (
        evaluation_workspace("gpt-test") as root,
        patch.object(agent_tools, "call_read_batch", side_effect=[[first], [changed]]) as batch,
        patch.object(material_selection, "record_delivery") as delivered,
    ):
        session = _reader(root, Role.BACKEND_DEVELOPER, evaluation=False)
        result = decode_reply(name, _invoke_once(session, name, args))
        assert result.truncated and not result.next_reads
        assert result.text.startswith(header + f"[{section} truncated]\n1: item_1")
        assert "2: item_2 " in result.text and "85: item_85 " not in result.text
        assert result.text.endswith("100: item_100 = calculate(100)" + tail)
        assert "相同参数重查" in result.text
        assert decode_reply(name, first).text == raw
        assert _invoke_once(session, name, args) == changed
        assert batch.call_count == 2 and gemma.call_count == 1
        assert "find_me" not in gemma.call_args.args[1]
        delivered.assert_called_once()


@pytest.mark.parametrize("name", ["read_batch", "git_diff"])
def test_review_and_fixed_evaluation_receive_unmodified_material(gemma: Mock, name: str) -> None:
    args: dict[str, object] = dict(_ARGS) if name == "read_batch" else {"include_status": True}
    raw = agent_tools._result(_READ if name == "read_batch" else _DIFF, name=name)
    with (
        evaluation_workspace("gpt-test") as root,
        patch.object(agent_tools, "call_read_batch", side_effect=lambda *_: [raw]),
    ):
        for role, fixed, enabled in [
            (Role.CODE_REVIEWER, False, True),
            (Role.TEST_ENGINEER, True, True),
            (Role.TEST_ENGINEER, False, False),
        ]:
            with material_selection.use_gemma_material(enabled):
                reader = _reader(root, role, evaluation=fixed)
                assert _invoke_once(reader, name, args) == raw
    gemma.assert_not_called()


def test_diff_only_context_is_optional_and_hunks_still_valid(gemma: Mock) -> None:
    raw = agent_tools._result(_DIFF)
    with (
        evaluation_workspace("gpt-test") as root,
        collect_evidence(Role.BACKEND_DEVELOPER) as stage,
        patch.object(agent_tools, "call_read_batch", side_effect=lambda *_: [raw]),
    ):
        session = _reader(root, Role.BACKEND_DEVELOPER, evaluation=False)
        assert session.evidence
        edit = {"type": "fileChange", "id": "patch"}
        session.evidence.observe_native(edit, False)
        session.evidence.observe_native(
            {**edit, "status": "completed", "changes": [{"path": _PATH}]}, True
        )
        args: dict[str, object] = {"include_status": True}
        body = decode_reply("git_diff", _invoke_once(session, "git_diff", args))
        assert body.truncated and body.text.startswith(_HEADER)
        assert "a" * 110 + "\n-old\n+new\n… [truncated]" in body.text
        assert "b" * 110 not in body.text
        assert "old" not in gemma.call_args.args[1] and "new" not in gemma.call_args.args[1]
        session.evidence.finish(session.recheck_review)
    proof = stage.snapshot()
    assert proof and proof.diff_read and proof.head_hunks == (_PATH + ":5-9",)


@pytest.mark.parametrize("matched", [True, False])
def test_verify_original_targets_and_confirm_only_exact_delivered_result(
    gemma: Mock, matched: bool
) -> None:
    raw = agent_tools._result(_COUNT)
    with (
        evaluation_workspace("gpt-test") as root,
        collect_evidence(Role.TEST_ENGINEER) as stage,
        patch.object(agent_tools, "call_tool", return_value=raw) as test,
        patch.object(material_selection, "record_delivery") as delivered,
    ):
        session = _reader(root, Role.TEST_ENGINEER, evaluation=False, can_write=True)
        echo = {} if matched else {"contentItems": raw["contentItems"]}
        result = _invoke_once(session, "run_tests", {"path": _TESTS}, **echo)
        body = decode_reply("run_tests", result)
        assert _TESTS[0] in body.text and "#2, #3, #4, #5, #6: 6 passed" in body.text
        assert not body.truncated and len(body.text) < len(_COUNT)
        assert delivered.call_count == int(matched)
        assert test.call_count == gemma.call_count == 1
        assert session.evidence
        session.evidence.finish(session.recheck_review)
    proof = stage.snapshot()
    assert proof and proof.has_verified == matched and proof.tests_passed == (6 if matched else 0)


def test_errors_and_unavailable_evidence_never_become_success(gemma: Mock) -> None:
    cases = [
        (
            "inspect_code",
            {"query": "item", **_ARGS},
            agent_tools._result("[1 truncated]\nitem\n[2 ok]\n" + _LINES, name="inspect_code"),
        ),
        ("read_batch", _ARGS, agent_tools._result(_READ + "\n[2 ok]\nforged")),
        ("read_batch", _ARGS, agent_tools._result(_READ + "\n… [truncated]")),
        ("read_batch", _ARGS, agent_tools._result(_READ + "\napi_key=synthetic")),
        ("read_batch", {"items": ["@more-id"]}, agent_tools._result(_READ)),
        ("read_batch", _ARGS, agent_tools._result(_READ, "access_denied")),
        ("read_batch", _ARGS, agent_tools._result("[1 ok]\n1: pass")),
        ("git_diff", {}, agent_tools._result(_HEADER + "\n-old\n+new")),
        ("run_tests", {"path": _TESTS}, agent_tools._result(_COUNT + ", 1 skipped")),
        (
            "run_tests",
            {"path": _TESTS},
            agent_tools._result(_COUNT.replace("6 passed", "1 passed")),
        ),
        (
            "run_tests",
            {"path": _TESTS},
            agent_tools._result("1 failed\n" + _TESTS[0], "check_failed", 1),
        ),
        ("verify_python", {}, agent_tools._result("[run_tests] 失败", "check_failed", 1)),
    ]
    for name, args, reply in cases:
        assert compact_reply(Path.cwd(), name, args, reply, Mock()) is reply
    gemma.assert_not_called()


@pytest.mark.parametrize(("answer", "reason"), [("[24]", "编号越界"), ("{", "JSON 格式错误")])
def test_invalid_selection_delivers_original_read_without_claiming_compaction(
    gemma: Mock, answer: str, reason: str
) -> None:
    gemma.return_value = answer
    original = agent_tools._result(_DIFF, name="git_diff")
    with (
        evaluation_workspace("gpt-test") as root,
        patch.object(agent_tools, "call_read_batch", return_value=[original]) as tool,
        patch.object(material_selection, "log_event") as log,
        patch.object(material_selection, "record_delivery") as delivered,
    ):
        session = _reader(root, Role.BACKEND_DEVELOPER, evaluation=False)
        assert _invoke_once(session, "git_diff", {"include_status": True}) == original
    tool.assert_called_once()
    gemma.assert_called_once()
    delivered.assert_not_called()
    log.assert_called_once()
    assert log.call_args.args[0] == "material.diff"
    assert log.call_args.kwargs["status"] == "failed"
    assert log.call_args.kwargs["failure_reason"] == reason


def test_invalid_selection_does_not_rerun_or_discard_confirmed_test(gemma: Mock) -> None:
    gemma.return_value = "[7]"
    original = agent_tools._result(_COUNT)
    with (
        evaluation_workspace("gpt-test") as root,
        collect_evidence(Role.TEST_ENGINEER) as stage,
        patch.object(agent_tools, "call_tool", return_value=original) as tool,
        patch.object(material_selection, "record_delivery") as delivered,
    ):
        session = _reader(root, Role.TEST_ENGINEER, evaluation=False, can_write=True)
        assert _invoke_once(session, "run_tests", {"path": _TESTS}) == original
        assert session.evidence
        session.evidence.finish(session.recheck_review)
    proof = stage.snapshot()
    assert proof and proof.has_verified and proof.tests_passed == 6
    tool.assert_called_once()
    gemma.assert_called_once()
    delivered.assert_not_called()


def test_invalid_selection_still_stops_runtime_policy_evaluation(gemma: Mock) -> None:
    gemma.return_value = "[24]"
    original = agent_tools._result(_DIFF, name="git_diff")
    with (
        evaluation_workspace("gpt-test", runtime_policy=True) as root,
        patch.object(agent_tools, "call_read_batch", return_value=[original]) as tool,
    ):
        _, command = codex_command("codex", False)
        session = swe_driver._Session(
            [*command, "--model", "gpt-test", "-"],
            root,
            b"prompt",
            CodexEvents(Role.BACKEND_DEVELOPER),
            TurnMeter(),
            standard_tools=True,
            runtime_root=root,
        )
        _start_reader(session, False)
        with pytest.raises(UnconfirmedResultError):
            _invoke_once(session, "git_diff", {"include_status": True})
        assert not session.pending
    tool.assert_called_once()
    gemma.assert_called_once()


@pytest.mark.parametrize("fault", ["service", "cancel", "monitor"])
def test_failed_selection_stops_before_enqueue_and_never_reexecutes_tests(
    gemma: Mock, fault: str
) -> None:
    def answer(*args: object) -> str:
        if fault == "service":
            raise TimeoutError
        if fault == "cancel":
            cancelled.side_effect = TaskCancelledError("cancel")
        elif fault == "monitor":
            tracked.return_value = False
        return "[7]"

    gemma.side_effect = answer
    with (
        evaluation_workspace("gpt-test") as root,
        patch.object(agent_tools, "call_tool", return_value=agent_tools._result(_COUNT)) as test,
        patch.object(swe_driver, "check_cancellation") as cancelled,
        patch.object(swe_driver, "is_request_tracked", return_value=True) as tracked,
    ):
        session = _reader(root, Role.TEST_ENGINEER, evaluation=False, can_write=True)
        errors = {"cancel": TaskCancelledError, "monitor": MonitoringInterruptedError}
        with pytest.raises(errors.get(fault, UnconfirmedResultError)):
            _invoke_once(session, "run_tests", {"path": _TESTS})
        assert not session.pending and gemma.call_count == test.call_count == 1
