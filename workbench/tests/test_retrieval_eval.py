"""用虚构源码验证题库约束和静态评测契约，不调用模型。"""

import json
from dataclasses import replace

import pytest

from workbench.evaluation.retrieval_eval import evaluate, score_case, validate_cases
from workbench.retrieval import Match, RetrievalResult
from workbench.retrieval.code_index import parse_symbols

_SOURCES = {
    "core/prices.py": "def subtotal(): return 6\ndef total(): return subtotal()",
    "tests/test_prices.py": "from core.prices import subtotal\ndef test_sum(): assert subtotal()",
}
_SYMBOLS = {k: v for p, text in _SOURCES.items() for k, v in parse_symbols(p, text).items()}
_CASE = {
    "id": "R01",
    "question": "查找 subtotal 及其调用方和测试",
    "reason": "模拟价格计算",
    "expected": ["core/prices.py:subtotal"],
    "caller": "core/prices.py:total",
    "test": "tests/test_prices.py:test_sum",
}
_EMPTY = {"id": "N01", "question": "未提供的业务", "reason": "范围外", "expected": []}


def test_evaluate_relations_and_empty() -> None:
    cases = validate_cases(json.dumps([_CASE, _EMPTY]).encode(), _SYMBOLS)
    report = evaluate(cases, _SOURCES, _SYMBOLS, use_gemma=False)
    summary = report["summary"]
    assert isinstance(summary, dict)
    assert summary["all"]["cases"] == 2 and summary["all"]["model_calls"] == 0
    assert summary["R"]["recall"] == summary["R"]["precision"] == 1
    assert summary["R"]["caller_hits"] == summary["R"]["test_hits"] == 1
    assert summary["N"]["correct_empty"] == 1 and summary["N"]["recall"] is None
    assert summary["eligible"]["cases"] == summary["bypassed"]["cases"] == 1


def test_evaluation_rejects_invalid_gold() -> None:
    for rows in (
        [],
        [_CASE, _CASE],
        [{**_CASE, "expected": ["core/prices.py:unknown"]}],
        [{**_CASE, "caller": "core/prices.py:subtotal"}],
        [{**_CASE, "test": "core/prices.py:total"}],
    ):
        with pytest.raises(ValueError):
            validate_cases(json.dumps(rows).encode(), _SYMBOLS)


def test_ambiguous_gold_must_cover_all_production_definitions() -> None:
    files = {
        "workbench/shop.py": "def total(): pass",
        "workbench/order.py": "class Order:\n    def total(self): pass",
        "workbench/basket.py": "def total(): pass",
        "workbench/tests/test_order.py": "def total(): pass",
    }
    symbols = {k: v for p, text in files.items() for k, v in parse_symbols(p, text).items()}
    expected = [
        "workbench/shop.py:total",
        "workbench/order.py:Order.total",
        "workbench/basket.py:total",
    ]
    case = dict(id="A01", question="所有 total 定义", reason="同名", expected=expected)
    assert validate_cases(json.dumps([case]).encode(), symbols)[0].expected == expected
    case["expected"] = expected[:2]
    with pytest.raises(ValueError, match="同名定义"):
        validate_cases(json.dumps([case]).encode(), symbols)


def test_evaluation_failure_never_counts_as_correct_empty() -> None:
    case = validate_cases(json.dumps([_EMPTY]).encode(), _SYMBOLS)[0]
    failure = RetrievalResult("failed", (), ("index",), (), 0.1, 1, 1, None)
    counts = score_case(case, failure, _SYMBOLS)
    assert counts["failed"] == counts["unknown_usage"] == 1
    partial = replace(failure, model_calls=2, model_usage_reports=1, model_tokens=11)
    assert score_case(case, partial, _SYMBOLS)["unknown_usage"] == 1
    assert not counts["correct_empty"] and not counts["exact"]
    item = Match("core/prices.py:total", 2, 2, "definition")
    for invalid in ((item, item), (replace(item, line=3),), (replace(item, name="fake"),)):
        with pytest.raises(ValueError):
            score_case(case, replace(failure, matches=invalid), _SYMBOLS)
