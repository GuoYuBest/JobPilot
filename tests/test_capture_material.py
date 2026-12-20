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
_HEADER = "@@ -1,2 +1,2 @@\n-old\n+new"
_DIFF = _HEADER + "\n " + _SECRET * 120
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
        patch.object(material_selection, "log_event"),
        patch("workbench.agents.handoff_summary._guard_handoff"),
    ):
        invoke = opened.return_value.__enter__.return_value.invoke
        invoke.return_value = _answer("[]")
        yield invoke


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
        assert _SECRET not in json.dumps(events, ensure_ascii=False)


def test_diff_preview_isolated_and_preparation_without_receipt(
    client: Mock, records: Records
) -> None:
    def respond(*args: object, **kwargs: object) -> AIMessage:
        assert current() is None and kwargs["config"] == {"callbacks": []}
        return _answer("[]")

    client.side_effect = respond
    original = agent_tools._result(_DIFF)
    result = compact_reply(Path.cwd(), "git_diff", {}, original, Mock())
    assert decode_reply("git_diff", original).text == _DIFF
    assert decode_reply("git_diff", result).text.startswith(_HEADER + "\n… [truncated]")
    candidate, answer, use = records
    preview = json.loads(client.call_args.args[0][-1].content)["candidates"]["1"]
    assert candidate["lengths"] == [len(preview)] == [512]
    assert candidate["stage"] == "g" and candidate["kind"] == "diff"
    assert answer["called"] and answer["picks"] == [] and answer["tokens"] == 15
    assert use["decision"] == answer["decision"] == candidate["decision"]
    assert use["action"] == "prepared" and use["before"] is use["after"] is None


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
        ("", "response"),
        (None, "service"),
    ],
)
def test_failed_selection_never_prepares(
    client: Mock, records: Records, reply: str | None, reason: str
) -> None:
    if reply is None:
        client.side_effect = TimeoutError(_SECRET)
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


def test_guard_still_stops_before_call_or_after_selection(client: Mock, records: Records) -> None:
    reply = agent_tools._result(_DIFF)
    for effects in ([TaskCancelledError], [None, TaskCancelledError]):
        with pytest.raises(TaskCancelledError):
            compact_reply(Path.cwd(), "git_diff", {}, reply, Mock(side_effect=effects))
        assert client.call_count == len(effects) - 1
    assert [record["event"] for record in records] == ["candidate", "result"]


def test_disabled_capture_preserves_compaction(client: Mock) -> None:
    with (
        patch.object(sample_store, "open_samples") as opened,
        request_context(_RID),
        development_cli(),
        capture_request(CaptureSettings(), _RID, resume=False, excluded=False),
    ):
        reply = agent_tools._result(_DIFF)
        assert compact_reply(Path.cwd(), "git_diff", {}, reply, Mock()) is not reply
        assert decisions.latest("g") is None
        client.assert_called_once()
        opened.assert_not_called()
