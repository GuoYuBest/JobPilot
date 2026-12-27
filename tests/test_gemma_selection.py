"""显式实验的两路召回与按角色选择只使用模拟模型。"""

import json
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import replace
from unittest.mock import Mock

import pytest
from langchain_core.messages import AIMessage

from backend.config.settings import LlmSettings
from workbench.agents import ROUTABLE_ROLES, Role
from workbench.context.code_map import select_handoff_evidence, select_role_evidence
from workbench.context.role_evidence import _candidates
from workbench.logger import retrieval_metrics
from workbench.models import query_features
from workbench.retrieval.code_index import Symbol, parse_symbols
from workbench.retrieval.index import SourceIndex
from workbench.retrieval.search import hybrid_file_candidates, rank_file_candidates
from workbench.retrieval.semantic_rank import SemanticRanker

_FILE = "workbench/context/invoice.py"
_TASK = f"在 {_FILE} 增加 Invoice 校验。"
_SOURCE = (
    'class Invoice:\n    """发票模型"""\n    def check(self): return "example-body"\n'
    "def save(item): return Invoice()\n"
    "def load(): pass\n"
)
_SYMBOLS = list(parse_symbols(_FILE, _SOURCE).values())
_CANDIDATES = [("definition", _SYMBOLS[1]), ("caller", _SYMBOLS[2]), ("dependency", _SYMBOLS[0])]
_ANSWER = '{"planning":[],"development":[3,2],"testing":[2,3],"review":[2]}'


@pytest.fixture
def scores(monkeypatch: pytest.MonkeyPatch) -> Mock:
    rank = Mock(return_value=[0.95, 0.9, 0.3, 0.8])
    monkeypatch.setattr(SemanticRanker, "scores", rank)
    return rank


def test_experiment_ranks_even_explicit_targets_and_skips_overlaps(scores: Mock) -> None:
    assert not hybrid_file_candidates(_TASK, _SYMBOLS)
    scores.assert_not_called()
    picks = rank_file_candidates(_TASK, _SYMBOLS)
    assert [s.name.partition(":")[2] for s in picks] == ["Invoice", "load", "save"]
    scores.assert_called_once()
    query, descriptions = scores.call_args.args
    assert _FILE not in query and "Invoice" in query
    assert len(descriptions) == 4 and "example-body" not in str(descriptions)


def test_experiment_requires_both_rankings(scores: Mock) -> None:
    assert not rank_file_candidates(f"寻找 {_FILE} 的退款证据", _SYMBOLS)
    scores.return_value = [0.0] * 4
    assert not rank_file_candidates(_TASK, _SYMBOLS)
    scores.return_value = [1.0]
    assert not rank_file_candidates(_TASK, _SYMBOLS)
    scores.side_effect = RuntimeError("模拟内部故障")
    assert not rank_file_candidates(_TASK, _SYMBOLS)
    assert scores.call_count == 4


def test_experiment_interleaves_the_two_rankings_and_limits_to_eight(scores: Mock) -> None:
    source = "".join(f"def row{i}(): pass\n" for i in range(10))
    symbols = list(parse_symbols(_FILE, source).values())
    scores.return_value = [i / 10 for i in range(10)]
    picks = rank_file_candidates(f"修改 {_FILE} 的 row0 和 row1", symbols)
    assert picks == [symbols[i] for i in (0, 9, 1, 8, 7, 6, 5, 4)]


def test_experiment_checks_scope_before_local_ranking(scores: Mock) -> None:
    for task in (_TASK + "x" * 4096, _TASK + " other.py", _TASK + " password=example"):
        assert not rank_file_candidates(task, _SYMBOLS)
    for path in ("workbench/context/test_invoice.py", "backend/invoice.py"):
        assert not rank_file_candidates(
            _TASK.replace(_FILE, path), list(parse_symbols(path, _SOURCE).values())
        )
    first, *rest = _SYMBOLS
    invalid: list[list[Symbol]] = [
        [first],
        _SYMBOLS * 17,
        [first, first],
        [replace(first, name="other.py:check"), *rest],
        [replace(first, card="api_key=example"), *rest],
        [replace(first, code="-----BEGIN PRIVATE KEY-----"), *rest],
    ]
    for symbols in invalid:
        assert not rank_file_candidates(_TASK, symbols)
    scores.assert_not_called()


@contextmanager
def _metered_reply(monkeypatch: pytest.MonkeyPatch, answer: str) -> Iterator[Mock]:
    local = LlmSettings.model_validate(
        {"model": "gemma4:12b", "base_url": "http://127.0.0.1:11434", "num_ctx": 8192}
    )
    client, event = Mock(), Mock()
    outer = ContextVar("outer", default=False)

    def reply(*args: object, **kwargs: object) -> AIMessage:
        assert not outer.get()
        return AIMessage(
            content=answer,
            response_metadata={"model": local.model, "done": True, "done_reason": "stop"},
            usage_metadata={"input_tokens": 90, "output_tokens": 30, "total_tokens": 120},
        )

    client.invoke.side_effect = reply
    monkeypatch.setattr(query_features, "get_assist_llm", lambda _: local)
    monkeypatch.setattr(query_features, "_open_client", lambda _: nullcontext(client))
    monkeypatch.setattr(retrieval_metrics, "log_event", event)
    monkeypatch.setattr(retrieval_metrics, "is_current_request", lambda _: True)
    token = outer.set(True)
    try:
        with retrieval_metrics.measure_trial_attempts(runtime=True) as attempts:
            yield client.invoke
    finally:
        outer.reset(token)
    assert [stage for _, stage in attempts] == ["locate"]
    event.assert_called_once()
    assert event.call_args.kwargs["gemma_tokens"] == 120 and _TASK not in str(event.call_args)
    client.invoke.assert_called_once()
    system, _ = client.invoke.call_args.args[0]
    assert _TASK not in system.text and "tools" not in client.invoke.call_args.kwargs


def test_role_cards_distinguish_inheritance_and_member_use(monkeypatch: pytest.MonkeyPatch) -> None:
    index = SourceIndex(
        {
            _FILE: (
                "class Record: pass\n"
                "class Detail: pass\n"
                "class Invoice(Record):\n    rows: list[Detail]\n"
                "def decode(blob): return Invoice.parse(blob)\n"
                "def label(row: Invoice): return 'private-body'\n"
                "def make(): return Invoice(), Invoice.parse(None)\n"
                "def unrelated(Invoice): return Invoice.parse(None)\n"
            ),
            "tests/test_invoice.py": (
                "from workbench.context.invoice import Invoice\n"
                "def test_load(): assert Invoice.parse(None)\n"
            ),
        }
    )
    primary = index.symbols[_FILE + ":Invoice"]
    candidates = _candidates(index, [primary], _TASK)
    with _metered_reply(monkeypatch, _ANSWER) as invoke:
        select_role_evidence(_TASK, candidates)
    _, data = invoke.call_args.args[0]
    payload = json.loads(data.text)
    rows = payload["provided"] + payload["candidates"]
    assert [row["symbol"].split()[0] for row in rows] == [s.name for _, s in candidates]
    assert {row["symbol"].split()[0].split(":")[1]: row["relation"] for row in rows} == {
        "Invoice": "definition",
        "Detail": "dependency",
        "Record": "base",
        "decode": "member",
        "label": "reference",
        "make": "caller",
        "test_load": "test_case",
    }
    assert "private-body" not in data.text and ".parse" not in data.text


def test_role_cards_limit_operations_to_target_and_bound_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    index = SourceIndex(
        {
            _FILE: "class Invoice: pass\nclass Other: pass\n",
            "workbench/context/storage.py": (
                "from pathlib import Path as File\n"
                "from .invoice import Invoice as Row, Other\n"
                "def load(p: File): return Row.model_validate_json(p.read_text())\n"
                "def save(p: File, row: Row):\n"
                "    Other.model_validate({'password': 'internal'})\n"
                "    Other.model_validate_json('{}')\n"
                "    p.write_text(row.model_dump_json())\n"
            ),
        }
    )
    primary = index.symbols[_FILE + ":Invoice"]
    with _metered_reply(monkeypatch, _ANSWER) as invoke:
        select_role_evidence(_TASK, _candidates(index, [primary], _TASK))
    _, data = invoke.call_args.args[0]
    cards = json.loads(data.text)["candidates"]
    assert len(cards) == 2 and all(row["relation"] == "member" for row in cards)
    load, save = [row["symbol"] for row in cards]
    assert "目标1.model_validate_json（JSON 反序列化）" in load and "Path.read_text" in load
    assert "目标1.model_dump_json" in save and "Path.write_text" in save
    assert data.text.count("反序列化") == 1
    assert "model_validate" not in save and "internal" not in data.text


def test_role_cards_preserve_original_ids_and_exclude_each_primary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    receipt, load = parse_symbols(
        _FILE, "class Receipt: pass\ndef load(blob): return Receipt.model_validate_json(blob)\n"
    ).values()
    rows = [*_CANDIDATES[:2], ("definition", receipt), ("member", load)]
    with _metered_reply(monkeypatch, _ANSWER.replace("3", "4")) as invoke:
        picks = select_role_evidence(_TASK, rows)
    assert picks[Role.BACKEND_DEVELOPER] == (4, 2)
    data = json.loads(invoke.call_args.args[0][1].text)
    assert [row["id"] for row in data["provided"]] == [1, 3]
    assert [row["id"] for row in data["candidates"]] == [2, 4]
    assert "目标3.model_validate_json（JSON 反序列化）" in data["candidates"][1]["symbol"]
    for field in invoke.call_args.kwargs["format"]["properties"].values():
        assert field["items"]["enum"] == [2, 4]
        assert field["maxItems"] == 2 and field["uniqueItems"]
    monkeypatch.setattr(query_features, "_invoke_gemma", Mock(return_value=_ANSWER))
    with pytest.raises(RuntimeError):
        select_role_evidence(_TASK, rows)


def test_only_primary_skips_role_inference_after_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invoke = Mock(side_effect=AssertionError)
    monkeypatch.setattr(query_features, "_invoke_gemma", invoke)
    assert select_role_evidence(_TASK, _CANDIDATES[:1]) == {role: () for role in ROUTABLE_ROLES}
    for task in (" ", "x" * 4097, _TASK + " password=example"):
        with pytest.raises(ValueError):
            select_role_evidence(task, _CANDIDATES[:1])
    invoke.assert_not_called()


def test_three_additional_choices_do_not_consume_primary_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answer = _ANSWER.replace("[3,2]", "[3,2,4]")
    with _metered_reply(monkeypatch, answer):
        picks = select_role_evidence(_TASK, [*_CANDIDATES, ("reference", _SYMBOLS[3])])
    assert picks[Role.BACKEND_DEVELOPER] == (3, 2, 4)


def test_role_cards_distinguish_cases_from_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    symbols = parse_symbols("tests/test_invoice.py", "def make(): pass\ndef test_load(): pass\n")
    with _metered_reply(monkeypatch, _ANSWER) as invoke:
        select_role_evidence(_TASK, [_CANDIDATES[0], *(("test", s) for s in symbols.values())])
    _, data = invoke.call_args.args[0]
    assert [row["relation"] for row in json.loads(data.text)["candidates"]] == [
        "test_helper",
        "test_case",
    ]


def test_role_prompt_pairs_inherited_rules_with_relevant_tests_only_for_distinct_gaps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    index = SourceIndex(
        {
            _FILE: "class Record: pass\nclass Invoice(Record): pass\n",
            "tests/test_invoice.py": "def test_invoice(): pass\n",
        }
    )
    cards = [
        ("definition", index.symbols[_FILE + ":Invoice"]),
        ("base", index.symbols[_FILE + ":Record"]),
        ("test", index.symbols["tests/test_invoice.py:test_invoice"]),
    ]
    with _metered_reply(monkeypatch, _ANSWER) as invoke:
        picks = select_role_evidence(_TASK, cards)
    invoke.assert_called_once()
    system, data = invoke.call_args.args[0]
    assert "base or validator" in system.text and "distinct gaps" in system.text
    assert [row["relation"] for row in json.loads(data.text)["candidates"]] == ["base", "test_case"]
    assert picks[Role.BACKEND_DEVELOPER] == (3, 2)
    assert picks[Role.PROJECT_MANAGER] == ()


def test_shared_check_can_use_the_same_dependency_across_roles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = _TASK + "追踪校验条件。"
    answer = '{"planning":[3],"development":[3],"testing":[3],"review":[3]}'
    with _metered_reply(monkeypatch, answer) as invoke:
        result = select_role_evidence(task, _CANDIDATES)
    assert result == {role: (3,) for role in ROUTABLE_ROLES}
    system, data = invoke.call_args.args[0]
    assert "shared question" in system.text and "explicit check" in system.text
    assert json.loads(data.text)["task"] == task


def test_role_cards_only_and_one_isolated_metered_call(monkeypatch: pytest.MonkeyPatch) -> None:
    with _metered_reply(monkeypatch, _ANSWER) as invoke:
        result = select_role_evidence(_TASK, _CANDIDATES)
    assert result == {
        Role.PROJECT_MANAGER: (),
        Role.BACKEND_DEVELOPER: (3, 2),
        Role.FRONTEND_DEVELOPER: (3, 2),
        Role.TEST_ENGINEER: (2, 3),
        Role.CODE_REVIEWER: (2,),
    }
    _, data = invoke.call_args.args[0]
    assert json.loads(data.text) == {
        "task": _TASK,
        "provided": [{"id": 1, "relation": "definition", "symbol": f"{_FILE}:Invoice class"}],
        "candidates": [
            {"id": 2, "relation": "caller", "symbol": f"{_FILE}:save (item) 引用[1]"},
            {"id": 3, "relation": "dependency", "symbol": f"{_FILE}:Invoice.check ()"},
        ],
    }


@pytest.mark.parametrize(
    "response",
    [
        _ANSWER[:-1],
        _ANSWER.replace('"review"', '"review":[1],"review"'),
        _ANSWER.replace('"review"', '"unknown"'),
        _ANSWER.replace("[2]", "[0]"),
        _ANSWER.replace("[2]", "[4]"),
        _ANSWER.replace("[2]", "[2,2]"),
        _ANSWER.replace("[2]", "[1]"),
        _ANSWER.replace("[2]", "[true]"),
        _ANSWER.replace("[2]", '["2"]'),
        _ANSWER.replace("[2]", "[2.0]"),
        _ANSWER.replace("[2]", "[1,2,3,4]"),
        TimeoutError("模拟内部故障"),
    ],
)
def test_invalid_role_answer_never_publishes_partial_results(
    monkeypatch: pytest.MonkeyPatch, response: str | TimeoutError
) -> None:
    invoke = Mock(side_effect=[response])
    monkeypatch.setattr(query_features, "_invoke_gemma", invoke)
    with pytest.raises(RuntimeError) as error:
        select_role_evidence(_TASK, _CANDIDATES)
    assert error.value.__context__ is None and str(response) not in str(error.value)
    invoke.assert_called_once()


def test_role_selection_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    invoke = Mock(return_value=_ANSWER)
    monkeypatch.setattr(query_features, "_invoke_gemma", invoke)
    items = [
        ("test", replace(_SYMBOLS[0], name=f"tests/test_example.py:test_item_{i}"))
        for i in range(14)
    ]
    for rows in (
        [],
        items,
        _CANDIDATES + items,
        _CANDIDATES * 2,
        [("bad", _SYMBOLS[3]), *_CANDIDATES],
    ):
        with pytest.raises(ValueError):
            select_role_evidence(_TASK, rows)
    with pytest.raises(ValueError):
        select_role_evidence(_TASK + " password=example", _CANDIDATES)
    invoke.assert_not_called()
    select_role_evidence(_TASK, _CANDIDATES + items[:-1])
    invoke.assert_called_once()


def test_handoff_sends_only_cards_and_preserves_order(monkeypatch: pytest.MonkeyPatch) -> None:
    with _metered_reply(monkeypatch, "[3,1]") as invoke:
        result = select_handoff_evidence(_TASK, _SYMBOLS[:3])
    assert result == (f"{_FILE}:save", f"{_FILE}:Invoice.check")
    system, data = invoke.call_args.args[0]
    assert system == query_features._HANDOFF_PROMPT.format_messages(text="")[0]
    assert "handoff" in system.text and _TASK not in system.text
    assert json.loads(data.text) == {
        "task": _TASK,
        "candidates": [
            {"id": 1, "symbol": f"{_FILE}:Invoice.check ()"},
            {"id": 2, "symbol": f"{_FILE}:Invoice class"},
            {"id": 3, "symbol": f"{_FILE}:save (item) 引用[2]"},
        ],
    }


def test_handoff_bounds_and_empty_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    invoke = Mock(side_effect=["[]", "[8,1,5]"])
    monkeypatch.setattr(query_features, "_invoke_gemma", invoke)
    symbols = list(parse_symbols(_FILE, "".join(f"def f{i}(): pass\n" for i in range(9))).values())
    first = symbols[0]
    for candidates in (
        [],
        symbols,
        [first, first],
        [replace(first, name="x" * 151)],
        [replace(first, card="api_key=example")],
        [replace(first, code="-----BEGIN PRIVATE KEY-----")],
    ):
        with pytest.raises(ValueError):
            select_handoff_evidence(_TASK, candidates)
    for task in (" ", _TASK + " password=example", "x" * 4097):
        with pytest.raises(ValueError):
            select_handoff_evidence(task, [first])
    invoke.assert_not_called()
    assert select_handoff_evidence(_TASK, [first]) == ()
    assert select_handoff_evidence("x" * 4096, symbols[:8]) == tuple(
        symbols[i].name for i in (7, 0, 4)
    )
    assert invoke.call_count == 2


@pytest.mark.parametrize("response", ["[0]", "[1,5]", "[1,1]", "[true]", TimeoutError("模拟故障")])
def test_handoff_propagates_failure_without_retry(
    monkeypatch: pytest.MonkeyPatch, response: str | TimeoutError
) -> None:
    invoke = Mock(side_effect=[response])
    monkeypatch.setattr(query_features, "_invoke_gemma", invoke)
    with pytest.raises(RuntimeError, match="本机候选选择失败"):
        select_handoff_evidence(_TASK, _SYMBOLS)
    invoke.assert_called_once()
