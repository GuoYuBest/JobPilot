"""模拟本机客户端，联测 G/H 的隔离、选材和准备状态。"""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest
from langchain_core.messages import AIMessage

from backend.config import get_assist_llm
from backend.config.settings import CaptureSettings, GemmaStages
from workbench.agents.handoff_summary import compact_handoff
from workbench.capture import decisions, sample_store
from workbench.capture.session import capture_request, current, development_cli
from workbench.logger import request_context
from workbench.logger.swe_tools import estimate_output_tokens
from workbench.models import material_selection, query_features
from workbench.tools import agent_tools
from workbench.tools.material_delivery import compact_reply
from workbench.tools.tool_reply import decode_reply
from workbench.workflow.intent.task_state import TaskCancelledError, UnconfirmedResultError

_RID = "e" * 32
_ON = CaptureSettings(enabled=True, stages=GemmaStages.all_enabled())
_SECRET = "模拟私密说明"
_SENSITIVE = "password=fictional_value。"
_HEADER = "@@ -1,2 +1,2 @@\n-old\n+new"
_CONTEXT = " " + _SECRET * 120 + "超长尾标"
_DIFF = _HEADER + "\n" + _CONTEXT
type Records = list[dict[str, Any]]


def _answer(content: str) -> AIMessage:
    return AIMessage(
        content=content,
        response_metadata={
            "model": get_assist_llm("retrieval").require_gemma(),
            "done": True,
            "done_reason": "stop",
            "prompt_eval_count": 12,
            "eval_count": 3,
        },
    )


@pytest.fixture
def client() -> Iterator[Mock]:
    with (
        patch.object(query_features, "_open_client") as opened,
        patch.object(material_selection, "log_event") as logged,
        patch("workbench.agents.handoff_summary._guard_handoff"),
    ):
        invoke = opened.return_value.__enter__.return_value.invoke
        invoke.return_value = _answer("[]")
        yield invoke
        assert _SECRET not in str(logged.call_args_list)
        assert _SENSITIVE not in str(logged.call_args_list)


@pytest.fixture
def records() -> Iterator[Records]:
    events: Records = []
    with (
        patch.object(sample_store, "open_samples") as opened,
        patch("workbench.capture.session._revision", return_value=None),
        request_context(_RID),
        development_cli(),
        capture_request(_ON, _RID, resume=False, excluded=False) as scope,
    ):
        assert scope
        store = opened.return_value.__enter__.return_value
        store.append.side_effect = lambda run, payload: events.append(json.loads(payload))
        scope.begin(resume=False, chat=True, build=None)
        yield events
        assert not scope.failed


def test_diff_preview_isolated_and_preparation_without_receipt(
    client: Mock, records: Records
) -> None:
    def respond(*args: object, **kwargs: object) -> AIMessage:
        assert current() is None and kwargs["config"] == {"callbacks": []}
        return _answer(" []\n")

    client.side_effect = respond
    original = agent_tools._result(_DIFF)
    result = compact_reply(Path.cwd(), "git_diff", {}, original, Mock())
    assert decode_reply("git_diff", original).text == _DIFF
    assert decode_reply("git_diff", result).text.startswith(_HEADER + "\n… [truncated]")
    candidate, answer, use = records
    system, user = client.call_args.args[0]
    assert json.loads(user.content)["candidates"] == {"1": _CONTEXT[:512]}
    assert candidate["originals"] == [_CONTEXT]
    assert candidate["candidates"] == [_CONTEXT[:512]] and candidate["lengths"] == [512]
    assert candidate["stage"] == "g" and candidate["kind"] == "diff"
    assert answer["called"] and answer["picks"] == [] and answer["tokens"] == 15
    assert answer["messages"] == [
        {"role": "system", "content": system.content},
        {"role": "user", "content": user.content},
        {"role": "assistant", "content": " []\n"},
    ]
    assert answer["schema"] == client.call_args.kwargs["format"]
    assert use["decision"] == answer["decision"] == candidate["decision"]
    assert use["action"] == "prepared" and use["before"] is use["after"] is None


def test_protected_diff_stays_out_of_selection(client: Mock, records: Records) -> None:
    reply = agent_tools._result(_DIFF + "\n " + _SENSITIVE)
    assert compact_reply(Path.cwd(), "git_diff", {}, reply, Mock()) is reply
    client.assert_not_called()
    assert records == [{"event": "skip", "stage": "g", "reason": "protected"}]


def test_small_read_savings_keep_original_and_capture_unused(
    client: Mock, records: Records
) -> None:
    args = {"items": ["workbench/tools/demo.py"]}
    text = "[1 ok]\nfirst = 1\nvalue = 23\n" + "x = 23\n" * 20 + "last = 0"
    original = agent_tools._result(text, name="read_batch")
    assert compact_reply(Path.cwd(), "read_batch", args, original, Mock()) is original
    client.assert_called_once()
    candidate, answer, use = records
    assert candidate["stage"] == "g" and candidate["kind"] == "read"
    assert answer["called"] and answer["status"] == "success" and answer["picks"] == []
    assert use["decision"] == answer["decision"] == candidate["decision"]
    assert use["action"] == "unused"
    assert use["before"] - use["after"] == 31


def test_handoff_captures_ordered_originals_before_preview_filter(
    client: Mock, records: Records
) -> None:
    client.return_value = _answer("[2]")
    value = _SENSITIVE + _SECRET + "。禁止修改。"
    after = compact_handoff({"document": {"feasibility": value}}, _RID)
    assert json.loads(after)["document"]["feasibility"] == f"…{_SECRET}。禁止修改。"
    candidate, answer, _ = records
    previews = ["[redacted]", f"feasibility {_SECRET}。"]
    assert candidate["originals"] == [f"feasibility {_SENSITIVE}", f"feasibility {_SECRET}。"]
    assert candidate["candidates"] == previews
    user = client.call_args.args[0][-1].content
    assert json.loads(user)["candidates"] == {"1": previews[0], "2": previews[1]}
    assert answer["messages"][1] == {"role": "user", "content": user}
    assert answer["picks"] == [2]


def test_same_reply_and_skips_never_reuse_previous_key(client: Mock, records: Records) -> None:
    client.return_value = _answer("[1]")
    for text in (_DIFF, _HEADER, _DIFF + "\n… [truncated]"):
        reply = agent_tools._result(text)
        assert compact_reply(Path.cwd(), "git_diff", {}, reply, Mock()) is reply
    client.assert_called_once()
    candidate, answer, use, no_candidates, protected = records
    assert answer["picks"] == [1]
    assert use["action"] == "unused" and use["decision"] == candidate["decision"]
    assert no_candidates["reason"] == "no_candidates" and protected["reason"] == "protected"


@pytest.mark.parametrize("protected", ["", "禁止修改。"])
def test_handoff_empty_choice_respects_restored_fields(
    client: Mock, records: Records, protected: str
) -> None:
    value = _SECRET + "。" + protected
    material: dict[str, object] = {"document": {"feasibility": value}}
    before = json.dumps(material, ensure_ascii=False, separators=(",", ":"))
    after = compact_handoff(material, _RID)
    assert json.loads(after)["document"]["feasibility"] == ("…" + protected if protected else value)
    candidate, answer, use = records
    assert candidate["stage"] == "h" and candidate["kind"] == "handoff"
    assert answer["picks"] == [] and answer["status"] == "success"
    assert use["action"] == ("prepared" if protected else "unused")
    assert use["decision"] == candidate["decision"]
    assert (use["before"], use["after"]) == (
        estimate_output_tokens(before),
        estimate_output_tokens(after),
    )
    compact_handoff({"document": {"feasibility": "禁止操作。"}}, _RID)
    assert len(records) == 4 and records[-1]["reason"] == "no_candidates"
    client.assert_called_once()


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        ("[", "json"),
        ("[true]", "schema"),
        ("[1,1]", "duplicate"),
        ("[2]", "range"),
        ("[0]", "range"),
        ("", "empty"),
        (" \t\n", "empty"),
        (None, "service"),
    ],
)
def test_failed_selection_never_prepares(
    client: Mock, records: Records, reply: str | None, reason: str
) -> None:
    if reply is None:
        client.side_effect = TimeoutError("模拟异常详情")
    else:
        client.return_value = _answer(reply)
    guard = Mock()
    with pytest.raises(UnconfirmedResultError):
        compact_reply(Path.cwd(), "git_diff", {}, agent_tools._result(_DIFF), guard)
    client.assert_called_once()
    assert guard.call_count == 2
    _, failure = records
    assert failure["called"] and failure["status"] == "failed" and failure["reason"] == reason
    assert failure["tokens"] == (None if reply is None else 15)
    assert "picks" not in failure
    if reply is None:
        assert "模拟异常详情" not in str(records)
        assert [m["role"] for m in failure["messages"]] == ["system", "user"]
    else:
        assert failure["messages"][-1] == {"role": "assistant", "content": reply}


@pytest.mark.parametrize(
    ("metadata", "extra", "reason"),
    [
        ({"model": None}, {}, "model"),
        ({"model_name": "private-model", "done_reason": "length"}, {}, "model"),
        ({"done_reason": "length"}, {}, "truncated"),
        ({"done_reason": "load"}, {}, "response"),
        ({}, {"tool_calls": ["private-command"]}, "unexpected"),
        ({}, {"reasoning_content": "private-thought"}, "unexpected"),
    ],
)
def test_response_failures_keep_only_text_and_category(
    client: Mock,
    records: Records,
    metadata: dict[str, object],
    extra: dict[str, object],
    reason: str,
) -> None:
    reply = _answer(" ")
    reply.response_metadata.update(metadata)
    reply.additional_kwargs.update(extra)
    client.return_value = reply
    with pytest.raises(UnconfirmedResultError):
        material_selection.select_material("handoff", ["first"], Mock())
    client.assert_called_once()
    _, failure = records
    assert failure["reason"] == reason and failure["tokens"] == 15
    assert failure["messages"][-1] == {"role": "assistant", "content": " "}
    assert "private-" not in str(records)


def test_guard_still_stops_before_call_or_after_selection(client: Mock, records: Records) -> None:
    reply = agent_tools._result(_DIFF)
    for effects in ([TaskCancelledError], [None, TaskCancelledError]):
        with pytest.raises(TaskCancelledError):
            compact_reply(Path.cwd(), "git_diff", {}, reply, Mock(side_effect=effects))
        assert client.call_count == len(effects) - 1
    assert [record["event"] for record in records] == ["candidate", "result"]


@pytest.mark.parametrize("nested", ["selection", "keywords"])
def test_nested_model_call_cannot_append_to_outer_decision(
    client: Mock, records: Records, nested: str
) -> None:
    def respond(*args: object, **kwargs: object) -> AIMessage:
        if client.call_count == 1:
            assert current() is None
            if nested == "selection":
                assert query_features.select_candidates("inner-task", ["inner-target"]) == (1,)
            else:
                assert len(query_features.extract_features("inner-task")) == 3
            return _answer("[]")
        return _answer("[1]" if nested == "selection" else '["Alpha","Beta","Gamma"]')

    client.side_effect = respond
    assert material_selection.select_material("read", ["outer"], Mock()) == ()
    assert client.call_count == 2
    _, result = records
    assert len(result["messages"]) == 3
    assert "inner-" not in str(records) and result["messages"][-1]["content"] == "[]"


def test_disabled_capture_preserves_compaction(client: Mock) -> None:
    with (
        patch.object(sample_store, "open_samples") as opened,
        request_context(_RID),
        development_cli(),
        capture_request(
            CaptureSettings(enabled=False), _RID, resume=False, excluded=False
        ) as scope,
    ):
        assert scope is None
        reply = agent_tools._result(_DIFF)
        assert compact_reply(Path.cwd(), "git_diff", {}, reply, Mock()) is not reply
        assert decisions.latest("g") is None
        client.assert_called_once()
        opened.assert_not_called()
