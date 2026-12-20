"""用模拟 LangChain 消息验证代码检索的本机模型边界与计量。"""

import json
from contextlib import nullcontext
from unittest.mock import Mock

import pytest
from langchain_core.messages import AIMessage

from backend.config.settings import LlmSettings
from workbench.models import query_features
from workbench.models.gemma import GemmaSession
from workbench.retrieval import CodeRetriever, RetrievalRequest

_TASK = "找出旧答卷 Run 的保存位置"
_STOCK = {
    "stock.py": (
        'def add(): "库存记录登记"\ndef check(): "库存记录核对"\ndef debit(): "库存记录扣除"'
    )
}
_LOCAL = LlmSettings.model_validate(
    {"model": "gemma4:12b", "base_url": "http://127.0.0.1:11434", "num_ctx": 2048}
)


def _reply(content: str, **metadata: object) -> AIMessage:
    return AIMessage(
        content=content,
        response_metadata={"model": _LOCAL.model, "done": True, "done_reason": "stop", **metadata},
    )


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Mock:
    model = Mock()
    monkeypatch.setattr(query_features, "get_assist_llm", Mock(return_value=_LOCAL))
    monkeypatch.setattr(query_features, "_open_client", lambda settings: nullcontext(model))
    return model


def test_session_tracks_usage_once_and_isolates_requests(client: Mock) -> None:
    first = _reply('["答卷", "Run", "run", "quiz_store"]', prompt_eval_count=50, eval_count=60)
    first.usage_metadata = {"input_tokens": 10, "output_tokens": 3, "total_tokens": 13}
    client.invoke.side_effect = [first, _reply("[2,1]", prompt_eval_count=70, eval_count=5)]
    session = GemmaSession()
    assert session.keywords(_TASK) == ("答卷", "Run", "quiz_store")
    assert session.tokens == 13
    assert session.select(_TASK, ["Run", "save"]) == (2, 1)
    assert (session.calls, session.failures, session.tokens) == (2, 0, 88)
    assert session.usage_reports == 2
    other = GemmaSession()
    assert (other.calls, other.failures, other.tokens) == (0, 0, None)


def test_empty_results_and_missing_usage(client: Mock) -> None:
    client.invoke.side_effect = [
        _reply("[]", prompt_eval_count=1),
        _reply("[]", prompt_eval_count=True, eval_count=4),
        _reply('["version"]', prompt_eval_count=0, eval_count=0),
    ]
    session = GemmaSession()
    assert session.keywords("Find legacy records") == ()
    assert session.select(_TASK, ["Run"]) == ()
    assert (session.calls, session.failures, session.tokens) == (2, 0, None)
    assert session.keywords("Handle previous versions") == ("version",)
    assert session.tokens == 0


@pytest.mark.parametrize("content", ['["Run","../tmp"]', '["执行"]', '["git"]', '["Run"'])
def test_invalid_expansion_still_counts_reported_tokens(client: Mock, content: str) -> None:
    client.invoke.return_value = _reply(content, prompt_eval_count=5, eval_count=7)
    session = GemmaSession()
    with pytest.raises(RuntimeError):
        session.keywords(_TASK)
    assert (session.calls, session.failures, session.tokens) == (1, 1, 12)
    client.invoke.assert_called_once()


def test_invalid_cards_unavailable_client_and_out_of_range_choice(client: Mock) -> None:
    session = GemmaSession()
    with pytest.raises(ValueError):
        session.select(_TASK, [])
    client.invoke.assert_not_called()
    client.invoke.side_effect = [TimeoutError("模拟原始错误"), _reply("[2]")]
    with pytest.raises(RuntimeError) as exc:
        session.keywords(_TASK)
    assert exc.value.__context__ is None and "模拟原始错误" not in str(exc.value)
    with pytest.raises(RuntimeError):
        session.select(_TASK, ["Run"])
    assert (session.calls, session.failures, session.tokens) == (3, 3, None)
    assert client.invoke.call_count == 2


@pytest.mark.parametrize(
    ("task", "picks", "expected"),
    [
        ("哪个函数负责库存记录的新增？", "[1]", ["add"]),
        ("找出库存记录的登记、核对和扣除函数", "[2,3,1]", ["check", "debit", "add"]),
        ("查找库存记录的退款凭证", "[]", []),
    ],
)
def test_definition_selection_isolates_task_and_keeps_valid_picks(
    client: Mock, task: str, picks: str, expected: list[str]
) -> None:
    client.invoke.side_effect = [_reply("[]"), _reply(picks), _reply("[]"), _reply("[]")]
    request = RetrievalRequest(
        task=task, role="backend_developer", scope=tuple(_STOCK), use_gemma=True
    )
    result = CodeRetriever(_STOCK).retrieve(request)
    assert result.model_calls == client.invoke.call_count == 2 and not result.model_failures
    assert result.status == ("partial" if expected else "not_found")
    assert [m.name for m in result.matches] == [f"stock.py:{name}" for name in expected]

    system, data = client.invoke.call_args.args[0]
    assert system.type == "system" and data.type == "human"
    assert task not in system.text and "stock.py" not in system.text
    payload = json.loads(data.text)
    assert payload["task"] == task
    cards = [row["symbol"] for row in payload["candidates"]]
    assert len(cards) == 3
    # 相同资料在不同用途下只改变系统提示，任务和卡片不变。
    GemmaSession().select(task, cards)
    query_features.select_candidates(task, cards, for_search=True)
    general, search = (call.args[0] for call in client.invoke.call_args_list[-2:])
    assert general[1] == search[1] == data
    assert len({general[0].text, search[0].text, system.text}) == 3
    assert "code search" in search[0].text and "主定义" in system.text


def test_conflicting_selection_purposes_do_not_call_model(client: Mock) -> None:
    with pytest.raises(ValueError, match="用途冲突"):
        query_features.select_candidates(_TASK, ["Run"], for_search=True, for_handoff=True)
    client.invoke.assert_not_called()


@pytest.mark.parametrize(
    ("task", "cards", "named"),
    [
        ("找出 Cart.save，并核对条件", ["a.py:Cart.save ()", "a.py:save ()"], True),
        ("找出 Cart.save_all", ["a.py:Cart.save ()"], False),
        ("找出 Cart.save", ["a.py:Cart.save ()", "b.py:Cart.save ()"], False),
        ("定位 Cart.save 和 Cart.load", ["a.py:Cart.save ()", "a.py:Cart.load ()"], False),
    ],
)
def test_named_primary_preserves_candidate_scope(
    client: Mock, task: str, cards: list[str], named: bool
) -> None:
    client.invoke.return_value = _reply("[1]")
    assert GemmaSession().select(task, cards, for_definitions=True) == (1,)
    system, data = client.invoke.call_args.args[0]
    prompt = query_features._NAMED_PROMPT if named else query_features._DEFINITION_PROMPT
    assert system == prompt.format_messages(text="")[0]
    assert task not in system.text and json.loads(data.text)["task"] == task


def test_parallel_search_keeps_multiple_targets(client: Mock) -> None:
    client.invoke.return_value = _reply("[2,1]")
    task = "查找保存函数和导出接口"
    cards = ["a.py 命中 L2", "b.py 命中 L5"]
    assert query_features.select_candidates(task, cards, for_search=True) == (2, 1)
    system, data = client.invoke.call_args.args[0]
    assert system == query_features._SELECTION_PROMPT.format_messages(text="")[0]
    assert json.loads(data.text)["task"] == task
    client.invoke.assert_called_once()


@pytest.mark.parametrize("failure", [_reply("[1,4]"), _reply("[1,1]"), TimeoutError()])
def test_bad_definition_selection_restores_whole_static_result(
    client: Mock, failure: AIMessage | TimeoutError
) -> None:
    engine = CodeRetriever(_STOCK)
    request = RetrievalRequest(
        task="哪个函数负责库存记录的新增？", role="backend_developer", scope=tuple(_STOCK)
    )
    static = engine.retrieve(request)
    assert len(static.matches) == 3
    client.invoke.side_effect = [_reply("[]"), failure]
    result = engine.retrieve(request.model_copy(update={"use_gemma": True}))
    assert result.model_calls == client.invoke.call_count == 2 and result.model_failures == 1
    assert (result.status, result.matches, result.missing) == (
        static.status,
        static.matches,
        static.missing,
    )
