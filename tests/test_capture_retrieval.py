"""检索 A–F 的调用、宿主采用与降级。只用模拟响应和虚构候选。"""

import json
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from langchain_core.messages import AIMessage
from test_gemma_client import _LOCAL as _ROLE_MODEL
from test_gemma_client import _MESSAGES as _ROLE_MESSAGES
from test_gemma_client import send as send

from backend.config.settings import CaptureSettings, GemmaStages, LlmSettings
from workbench.agents import Role
from workbench.capture import decisions, sample_store
from workbench.capture.session import capture_request, current, development_cli
from workbench.context.code_map import (
    select_handoff_evidence,
    select_related_evidence,
    select_role_evidence,
)
from workbench.logger import request_context
from workbench.models import query_features
from workbench.models.gemma_client import invoke_gemma, open_gemma_client
from workbench.models.material_selection import use_gemma_material
from workbench.retrieval.code_index import parse_symbols
from workbench.retrieval.code_search import code_guidance
from workbench.retrieval.project_ranking import retrieval_session
from workbench.tools import agent_tools, retrieval_scope, search_delivery
from workbench.workflow.intent.task_state import TaskCancelledError

_RID = "a" * 32
_DEV = Role.BACKEND_DEVELOPER
_FILE = "workbench/context/cards.py"
_OTHER = "workbench/context/shop.py"
_TASK = "定位扣款登记的实现"
_LOCAL = LlmSettings.model_validate(
    {"model": "gemma4:12b", "base_url": "http://127.0.0.1:11434", "num_ctx": 8192}
)
_GROUPS = '{"planning":[],"development":[2],"testing":[2],"review":[]}'
type Events = list[dict[str, object]]


def _only(keys: str) -> GemmaStages:
    return GemmaStages.all_disabled().model_copy(update=dict.fromkeys(keys, True))


def _reply(content: str, *, stop: bool = True) -> AIMessage:
    return AIMessage(
        content,
        response_metadata={
            "model": _LOCAL.model,
            "done": stop,
            "done_reason": "stop",
            "prompt_eval_count": 21,
            "eval_count": 3,
        },
    )


@pytest.fixture
def model() -> Iterator[Mock]:
    with (
        patch.object(query_features, "_open_client") as client,
        patch.object(query_features, "get_assist_llm", return_value=_LOCAL),
        patch.object(decisions, "get_assist_llm", return_value=_LOCAL),
    ):
        yield client.return_value.__enter__.return_value.invoke


@pytest.fixture
def events(request: pytest.FixtureRequest) -> Iterator[Events]:
    config = CaptureSettings(enabled=True, stages=_only(getattr(request, "param", "abcdef")))
    rows: Events = []
    with (
        patch.object(sample_store, "open_samples") as op,
        patch("workbench.capture.session._revision", return_value=None),
        request_context(_RID),
        development_cli(),
        capture_request(config, _RID, resume=False, excluded=False) as scope,
    ):
        assert scope
        store = op.return_value.__enter__.return_value
        store.append.side_effect = lambda run, data: rows.append(json.loads(data))
        scope.begin(resume=False, chat=False, build=None)
        yield rows
        assert not scope.failed
    assert all("messages" not in row for row in rows if not row.get("called"))


@pytest.mark.parametrize("terms,action", [('["charge","Charge"]', "applied"), ("[]", "unused")])
def test_code_expansion_and_global_empty_selection(
    events: Events, model: Mock, tmp_path: Path, terms: str, action: str
) -> None:
    sources = {
        _FILE: 'def charge():\n    """扣款登记"""\n    return 1',
        _OTHER: 'def refund():\n    """扣款登记撤销"""\n    pass',
    }
    model.side_effect = [_reply(terms), _reply("[]")]
    with (
        retrieval_session(_TASK, "gemma_code", _only("ab")),
        patch.object(retrieval_scope, "load_sources", return_value=sources),
    ):
        for _ in range(2):
            assert not retrieval_scope.discover_code(tmp_path, "task", _DEV).rows
    assert model.call_count == 2
    a, words, expansion, b, selected, decision, *skips = events
    assert a["stage"] == "a" and b["stage"] == "b"
    assert a["subject"] == _TASK
    assert words.get("outputs", []) == (["charge"] if action == "applied" else [])
    assert bool(words.get("outputs")) == (action == "applied")
    assert expansion["decision"] == a["decision"] and expansion["action"] == action
    assert selected["picks"] == [] and selected["status"] == "success"
    assert decision["decision"] == b["decision"] and decision["action"] == "applied"
    assert [row["reason"] for row in skips] == ["cache", "cache"]


def test_legacy_words_excluded_and_file_choice_uses_b(
    events: Events, model: Mock, tmp_path: Path
) -> None:
    model.side_effect = [_reply('["charge","payment","receipt"]'), _reply("[]")]
    assert query_features.extract_features(_TASK)
    source = b'def first(): return "payment"\ndef second(): return "receipt"\n'
    with (
        retrieval_session(f"修改 {_FILE} payment receipt", "gemma_code"),
        patch("workbench.retrieval.code_search._target_paths", return_value=[_FILE]),
        patch("workbench.retrieval.code_search.read_snapshot", return_value=source),
    ):
        assert code_guidance(tmp_path, "task")
        assert code_guidance(tmp_path, "test")
    assert model.call_count == 2
    candidate, result, use, reused = events
    assert candidate["stage"] == "b" and result["picks"] == []
    assert use["action"] == "unused" and reused["reason"] == "cache"


def test_snapshot_changed_after_selection_rejects_pick(
    events: Events, model: Mock, tmp_path: Path
) -> None:
    sources = {
        _FILE: 'def charge():\n    """扣款登记"""\n    return 1',
        _OTHER: 'def refund():\n    """扣款登记撤销"""\n    pass',
    }
    changed = {**sources, _FILE: sources[_FILE] + "\n"}
    model.return_value = _reply("[1]")
    with (
        retrieval_session(_TASK, "gemma_code", _only("b")),
        patch.object(
            retrieval_scope, "load_sources", side_effect=[sources, changed, changed, changed]
        ),
    ):
        assert not retrieval_scope.discover_code(tmp_path, "task", _DEV).rows
        assert retrieval_scope.discover_code(tmp_path, "task", _DEV).rows
    model.assert_called_once()
    candidate, result, use, skip = events
    assert candidate["stage"] == "b" and result["picks"] == [1]
    # 文件摘要不再匹配，宿主先按范围变化中止，再判断调用额度。
    assert use["action"] == "unused" and skip["reason"] == "scope"


def test_no_extras_skip_role_call_and_do_not_reuse_previous_decision(
    events: Events, model: Mock
) -> None:
    model.return_value = _reply(_GROUPS)
    with use_gemma_material(True):
        query_features.select_role_cards(_TASK, [("definition", _FILE), ("test", _OTHER)])
        assert not any(query_features.select_role_cards(_TASK, [("definition", _FILE)]).values())
    model.assert_called_once()
    candidate, result, skip = events
    assert candidate["decision"] == result["decision"]
    assert skip["reason"] == "no_candidates" and "decision" not in skip


def test_sensitive_role_input_skips_before_candidate_capture(events: Events, model: Mock) -> None:
    symbols = list(parse_symbols(_FILE, "def charge(): pass\ndef check(): charge()").values())
    cards = [("definition", symbols[0]), ("caller", symbols[1])]
    task = _TASK + " password=private"
    with use_gemma_material(True), pytest.raises(ValueError):
        select_role_evidence(task, cards)
    with pytest.raises(ValueError):
        select_related_evidence(task, cards)
    with pytest.raises(ValueError):
        select_handoff_evidence(task, symbols)
    model.assert_not_called()
    assert [item["stage"] for item in events] == ["de", "d", "f"]
    assert all(item["event"] == "skip" and item["reason"] == "ineligible" for item in events)


@pytest.mark.parametrize(
    "answer,reason",
    [
        (_reply("[1,1]"), "duplicate"),
        (_reply("[0]"), "range"),
        (_reply("[3]"), "range"),
        (_reply("[true]"), "schema"),
        (_reply("  [1\r\n"), "json"),
        (_reply("[1]", stop=False), "response"),
        (RuntimeError("private"), "service"),
    ],
)
def test_call_failures_keep_cost_and_reason(
    events: Events, model: Mock, answer: object, reason: str
) -> None:
    model.side_effect = [answer]
    tokens: list[int] = []
    with pytest.raises(RuntimeError, match="本机候选选择失败"):
        query_features.select_candidates(_TASK, [_FILE, _OTHER], record_tokens=tokens.append)
    model.assert_called_once()
    candidate, failure = events
    assert candidate["lengths"] == [len(_FILE), len(_OTHER)]
    assert failure["decision"] == candidate["decision"] and failure["called"] is True
    assert failure["reason"] == reason and failure["status"] == "failed"
    assert candidate["subject"] == _TASK and candidate["candidates"] == [_FILE, _OTHER]
    messages = failure["messages"]
    assert isinstance(messages, list) and failure["schema"] == model.call_args.kwargs["format"]
    assert [m["content"] for m in messages[:2]] == [m.content for m in model.call_args.args[0]]
    if isinstance(answer, AIMessage):
        assert messages[-1] == {"role": "assistant", "content": answer.content}
    else:
        assert len(messages) == 2 and "private" not in str(events)
    assert failure["tokens"] == (None if reason == "service" else 24)
    assert tokens == ([] if reason == "service" else [24])


@pytest.mark.parametrize("failure", ["close", "callback"])
def test_missing_identity_survives_secondary_failures(events: Events, failure: str) -> None:
    reply = _reply("[1]")
    del reply.response_metadata["model"]
    record = Mock()
    with patch.object(query_features, "_open_client") as opened:
        client = opened.return_value
        client.__enter__.return_value.invoke.return_value = reply
        if failure == "close":
            client.__exit__.side_effect = RuntimeError("private-close")
        else:
            record.side_effect = RuntimeError("private-callback")
        with pytest.raises(RuntimeError, match="本机候选选择失败"):
            query_features.select_candidates(_TASK, [_FILE, _OTHER], record_tokens=record)
    client.__enter__.return_value.invoke.assert_called_once()
    record.assert_called_once_with(24)
    _, result = events
    assert result["reason"] == "model" and result["tokens"] == 24
    assert "private-" not in str(events)


def test_nested_usage_callback_does_not_overwrite_identity_failure(
    events: Events, model: Mock
) -> None:
    reply = _reply("[1]")
    del reply.response_metadata["model"]
    model.side_effect = [reply, _reply('["Alpha","Beta","Gamma"]')]

    def record(count: int) -> None:
        assert count == 24
        query_features.extract_features("inner-private")

    with pytest.raises(RuntimeError, match="本机候选选择失败"):
        query_features.select_candidates(_TASK, [_FILE], record_tokens=record)
    assert model.call_count == 2
    _, result = events
    assert result["reason"] == "model" and "inner-private" not in str(events)


@pytest.mark.parametrize("inside_callback", [False, True])
def test_nested_local_role_cannot_overwrite_capture(
    events: Events, model: Mock, send: Mock, inside_callback: bool
) -> None:
    outer = _reply("[1]")
    del outer.response_metadata["model"]

    def nested() -> None:
        with open_gemma_client(_ROLE_MODEL) as client:
            invoke_gemma(client, _ROLE_MODEL, _ROLE_MESSAGES, schema=None, output_limit=48)

    def invoke(*args: object, **kwargs: object) -> AIMessage:
        if not inside_callback:
            nested()
            raise TimeoutError
        return outer

    model.side_effect = invoke
    with pytest.raises(RuntimeError, match="本机候选选择失败"):
        query_features.select_candidates(
            _TASK, [_FILE], record_tokens=(lambda _: nested()) if inside_callback else None
        )
    send.assert_called_once()
    _, result = events
    assert result["reason"] == ("model" if inside_callback else "service")
    assert result["tokens"] == (24 if inside_callback else None)
    assert "private" not in str(events)


def test_preflight_no_model_and_isolated_context(events: Events, model: Mock) -> None:
    with pytest.raises(RuntimeError):
        query_features.select_candidates(_TASK, ["长" * 3000])
    model.assert_not_called()
    assert events[-1]["reason"] == "preflight" and events[-1]["called"] is False

    def answer(*args: object, **kwargs: object) -> AIMessage:
        assert current() is None
        return _reply("[2,1]")

    model.side_effect = answer
    assert query_features.select_candidates(_TASK, [_FILE, _FILE]) == (2, 1)
    assert events[-1]["picks"] == [2, 1] and events[-1]["tokens"] == 24
    cards = events[-2]["candidates"]
    assert isinstance(cards, list) and cards[0] == cards[1]


@pytest.mark.parametrize("events", ["d", "e", "de"], indirect=True)
def test_joint_selection_requires_both_switches(events: Events, model: Mock) -> None:
    model.return_value = _reply(_GROUPS)
    with use_gemma_material(True):
        choices = query_features.select_role_cards(
            _TASK, [("definition", _FILE), ("test", _OTHER), ("definition", "private")]
        )
    model.assert_called_once()
    assert choices[_DEV] == (2,)
    scope = current()
    assert scope
    if not (scope.settings.stages.d and scope.settings.stages.e):
        assert events == []
        return
    candidate, result = events
    assert candidate["stage"] == "de" and candidate["provided"] == [1, 3]
    assert candidate["candidates"] == [
        f"definition {_FILE}",
        f"test {_OTHER}",
        "definition private",
    ]
    assert result["groups"] == {role.value: list(ids) for role, ids in choices.items()}


@pytest.mark.parametrize(
    "answer,reason",
    [
        (_GROUPS.replace("[2]", "[1]"), "range"),
        (_GROUPS.replace("[2]", "[2,2]"), "duplicate"),
        (_GROUPS.replace("{", '{"planning":[],'), "duplicate"),
        (_GROUPS[:-1], "json"),
        ("{}", "schema"),
    ],
)
def test_role_failure_discards_all_groups(
    events: Events, model: Mock, answer: str, reason: str
) -> None:
    model.return_value = _reply(answer)
    with use_gemma_material(True, _only("e")), pytest.raises(RuntimeError):
        query_features.select_role_cards(_TASK, [("definition", _FILE), ("test", _OTHER)])
    assert events[0]["stage"] == "e" and events[1]["reason"] == reason
    assert "groups" not in events[1]


@pytest.mark.parametrize("stage", ["d", "e", "de"])
@pytest.mark.parametrize("fail", [False, True])
def test_role_and_handoff_adoption_and_cache(
    events: Events, model: Mock, tmp_path: Path, stage: str, fail: bool
) -> None:
    sources = {
        _FILE: "def adjust(): return 1\ndef charge(): return adjust()",
        _OTHER: "from .cards import charge\ndef sell(): return charge()",
    }
    model.side_effect = [
        _reply("[1]" if stage == "d" else _GROUPS),
        _reply("[9]" if fail else "[1]"),
    ]
    stages = _only(stage + "f")
    with (
        retrieval_session("定位 charge 函数", "gemma_code", stages),
        use_gemma_material(True, stages),
        patch.object(retrieval_scope, "load_sources", return_value=sources),
        patch("workbench.context.role_evidence._guard_selection"),
    ):
        for _ in range(2):
            evidence = retrieval_scope.discover_code(
                tmp_path, "task", _DEV, preferred=frozenset({_FILE + ":adjust"})
            )
            assert evidence.has_role_selection is not fail
    assert model.call_count == 2
    role, _, handoff, result, first, second, *skips = events
    assert role["stage"] == stage and handoff["stage"] == "f"
    assert result["status"] == ("failed" if fail else "success")
    assert role["decision"] == first["decision"] and handoff["decision"] == second["decision"]
    assert first["action"] == second["action"] == ("unused" if fail else "applied")
    assert [r["reason"] for r in skips] == (["limit"] if fail else ["cache"]) * 2


@pytest.mark.parametrize("action", ["applied", "unused", "rejected"])
def test_search_guard_and_savings(events: Events, model: Mock, tmp_path: Path, action: str) -> None:
    original = agent_tools._result(f"{_FILE}:1: a\n{_OTHER}:2: " + "x" * 2400, name="search_code")
    model.return_value = _reply("[2]" if action == "unused" else "[1]")
    replies = [original]
    guard = Mock(side_effect=[None, TaskCancelledError()] if action == "rejected" else None)
    with (
        retrieval_session(_TASK, "gemma_code"),
        patch.object(search_delivery, "has_public_paths", return_value=True),
    ):
        try:
            search_delivery.filter_search_results(
                tmp_path, _DEV, [("search_code", {"query": "a"})], replies, guard
            )
        except TaskCancelledError:
            assert action == "rejected"
        else:
            assert action != "rejected"
    model.assert_called_once()
    candidate, result, use = events
    assert candidate["stage"] == "c" and result["status"] == "success"
    assert use["action"] == action and (replies[0] is original) == (action != "applied")
