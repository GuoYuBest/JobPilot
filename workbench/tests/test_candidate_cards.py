"""同名建议与默认选择隔离，不运行模型。"""

from pathlib import Path
from unittest.mock import patch

import pytest

from workbench.agents import Role
from workbench.context.source_context import build_source_context
from workbench.retrieval import CodeRetriever, RetrievalRequest
from workbench.retrieval.code_index import Symbol, parse_symbols
from workbench.retrieval.code_search import build_candidate_cards
from workbench.retrieval.project_ranking import retrieval_session
from workbench.retrieval.selector import candidate_evidence
from workbench.tools import retrieval_scope

_TASK = "定位扣款登记和订单汇总，如何核对 UUID"
_SOURCE = '''
def charge(item):
    """扣款登记和金额计算。private-doc。"""
    # 订单汇总 private-comment
    trace_private = UUID(item)
    return settle(trace_private), undo, "private-literal"

def undo():
    """撤销扣款登记"""
    return "private-doc"

def settle(item):
    return item
'''


def _pool(source: str = _SOURCE) -> list[Symbol]:
    return list(parse_symbols("workbench/context/shop.py", source).values())


def test_cards_distinguish_calls_and_references_without_copying_source() -> None:
    pool = _pool()
    assert candidate_evidence(pool[0], _TASK) == (("扣款登记",), ("订单汇总", "UUID"))
    assert build_candidate_cards(pool) == [
        f"{pool[0].name} (item) 引用[2, 3]",
        f"{pool[1].name} ()",
        f"{pool[2].name} (item)",
    ]


def test_noise_exclusions_and_secrets_add_no_evidence() -> None:
    symbol = _pool(_SOURCE.replace("扣款登记", "定位函数实现和测试代码调用"))[0]
    task = "定位函数实现和测试代码调用，charge，def return，排除金额计算"
    assert candidate_evidence(symbol, task) == ((), ())
    assert candidate_evidence(symbol, "订单汇总，password=example") == ((), ())
    sensitive = _pool(_SOURCE.replace("private-comment", "api_key=example"))[0]
    assert candidate_evidence(sensitive, _TASK) == ((), ())
    assert candidate_evidence(symbol, "订单汇总" * 2000) == ((), ())


def test_only_contiguous_task_text_and_stable_bounded_evidence() -> None:
    symbol = _pool('def f():\n    """扣款 款登 登记 退款结算 金额核对 账单明细"""\n    pass')[0]
    doc, body = candidate_evidence(symbol, "扣款登记")
    assert doc == ("扣款", "登记") and body == ()
    task = "扣款登记 金额核对 退款结算 账单明细"
    assert candidate_evidence(symbol, task) == (("金额核对", "退款结算"), ())
    long = _pool('def f():\n    """甲乙丙丁戊己庚辛壬癸"""\n    return process(identifier)')[0]
    assert candidate_evidence(long, "甲乙丙丁戊己庚辛壬癸 PROCESS") == (
        ("甲乙丙丁戊己庚辛", "壬癸"),
        ("PROCESS",),
    )


_FILES = {
    "workbench/context/cards.py": 'def charge(x):\n    """扣款登记 private-doc"""\n    return x',
    "workbench/context/shop.py": "from .cards import charge as pay\ndef charge(x): return pay(x)",
    "tests/test_cards.py": "from workbench.context.cards import charge\ndef test_pay(): charge(1)",
}
_QUERY = "找出实现扣款登记的 charge 函数"


def _request(
    files: dict[str, str], task: str = _QUERY, *, limit: int = 10, enabled: bool = True
) -> RetrievalRequest:
    return RetrievalRequest(
        scope=tuple(files),
        task=task,
        role="backend_developer",
        use_gemma=enabled,
        max_results=limit,
    )


def test_recommendation_preserves_ambiguity_and_caller_coordinate_once() -> None:
    engine = CodeRetriever(_FILES)
    with (
        patch("workbench.models.gemma.extract_features", side_effect=AssertionError),
        patch("workbench.models.gemma.select_candidates", return_value=(1,)) as model,
    ):
        result = engine.retrieve(_request(_FILES))
        assert result.model_calls == 1 and result.model_failures == 0
        assert result.status == "ambiguous" and result.needs_codex
        assert "unique_definition" in result.missing and not engine.python_locations(result)
        assert [(m.name, m.relation) for m in result.matches] == [
            ("workbench/context/cards.py:charge", "definition"),
            ("workbench/context/shop.py:charge", "alternative"),
            ("tests/test_cards.py:test_pay", "test"),
        ]
        cards = model.call_args.args[1]
        assert "职责词 扣款登记" in cards[0] and "直接调用[1]" in cards[1]
        assert "private-doc" not in repr(model.call_args)
        limited = engine.retrieve(_request(_FILES, limit=2))
        assert limited.matches == result.matches[:2]


@pytest.mark.parametrize("choice", [(), (1, 2), (2,), (4,), RuntimeError, ValueError])
def test_no_single_supported_pick_preserves_all_static_results(choice: object) -> None:
    engine = CodeRetriever(_FILES)
    static = engine.retrieve(_request(_FILES, enabled=False))
    failed = isinstance(choice, type)
    with patch(
        "workbench.models.gemma.select_candidates",
        return_value=choice,
        side_effect=choice if failed else None,
    ):
        result = engine.retrieve(_request(_FILES))
        assert (result.matches, result.missing, result.status) == (
            static.matches,
            static.missing,
            static.status,
        )
        assert result.model_calls == 1 and result.model_failures == int(failed)


@pytest.mark.parametrize(
    "task",
    [
        "定位 charge 函数",
        "找出负责扣款登记的两处 charge 定义，都给我",
        "定位扣款登记的 2 个 charge 函数",
        "定位扣款登记的 charge 函数，均给出",
        "定位扣款登记的 charge 函数，都列一下",
        "请列全负责扣款登记的 charge 函数",
        "找全负责扣款登记的 charge 定义",
        "定位扣款登记，逐一查找 charge 定义",
        "定位扣款登记，穷举 charge 同名定义",
        "定位扣款登记的 charge 函数，保留每处同名定义",
        "查找扣款登记的 charge 全量定义",
        "请查找扣款登记的 charge 函数和 refund 函数",
        "定位扣款登记的全部 charge 定义",
        "比较 charge 函数的扣款登记",
        "找出 charge 和 refund 扣款登记函数",
        "定位 charge 扣款登记，排除辅助模块",
        "定位 charge 扣款登记，保留歧义",
        "定位 charge 扣款登记，检查 GET /cards",
        "定位 charge 扣款登记，参考 cards.py",
    ],
)
def test_static_tasks_skip_model(task: str) -> None:
    with patch("workbench.models.gemma.select_candidates", side_effect=AssertionError):
        assert not CodeRetriever(_FILES).retrieve(_request(_FILES, task)).model_calls


def test_incomplete_or_indistinguishable_pools_skip_model() -> None:
    with patch("workbench.models.gemma.select_candidates", side_effect=AssertionError):
        for extra in (
            {"bad.py": "def"},
            {"dup.py": "class D:\n    def charge(self): pass\n" * 2},
            {"dup.py": "def charge(): pass\ndef charge(): pass"},
            {"a.py": "def charge(): pass", "b.py": "def charge(): pass"},
            {"workbench/context/shop.py": _FILES["workbench/context/cards.py"]},
        ):
            files = {**_FILES, **extra}
            assert not CodeRetriever(files).retrieve(_request(files)).model_calls
        assert not CodeRetriever(_FILES).retrieve(_request(_FILES, limit=1)).model_calls


def test_shared_suggestion_across_roles_without_excerpts(tmp_path: Path) -> None:
    with (
        retrieval_session(_QUERY, "gemma_code"),
        patch.object(retrieval_scope, "load_sources", return_value=_FILES),
        patch.object(retrieval_scope, "log_event"),
        patch("workbench.models.gemma.select_candidates", return_value=(1,)) as model,
    ):
        for role in (Role.BACKEND_DEVELOPER, Role.TEST_ENGINEER, Role.CODE_REVIEWER):
            text = build_source_context(tmp_path, "task", role=role)
            assert "ambiguous" in text and "仍需确认" in text
            assert (
                text.index("definition workbench")
                < text.index("alternative workbench")
                < text.index("test tests")
            )
            assert "def charge" not in text and "private-doc" not in text
        model.assert_called_once()


def test_mixed_language_candidates_remain_coordinates_only() -> None:
    files = {**_FILES, "ui.ts": "export function charge() {return 4}"}
    engine = CodeRetriever(files)
    with patch("workbench.models.gemma.select_candidates", return_value=(1,)):
        result = engine.retrieve(_request(files))
    assert result.status == "ambiguous" and not engine.python_locations(result)
    assert [(m.name, m.relation) for m in result.matches[:3]] == [
        ("workbench/context/cards.py:charge", "definition"),
        ("workbench/context/shop.py:charge", "alternative"),
        ("ui.ts:charge", "alternative"),
    ]


def test_substring_of_another_definition_is_not_distinct_evidence() -> None:
    files = {**_FILES, "workbench/context/shop.py": 'def charge(): "登记"'}
    with patch("workbench.models.gemma.select_candidates", return_value=(2,)) as model:
        result = CodeRetriever(files).retrieve(_request(files))
        model.assert_called_once()
        assert [m.relation for m in result.matches[:2]] == ["definition", "definition"]


def test_choose_one_from_a_named_pair_is_not_a_request_for_all() -> None:
    with patch("workbench.models.gemma.select_candidates", return_value=(1,)) as model:
        result = CodeRetriever(_FILES).retrieve(
            _request(_FILES, "两个 charge 函数中，哪个实现扣款登记？")
        )
        model.assert_called_once()
        assert [m.relation for m in result.matches[:2]] == ["definition", "alternative"]
