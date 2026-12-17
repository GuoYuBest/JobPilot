"""中文题库、离线判分及回答与评分标准的隔离。"""

import socket
from contextlib import nullcontext
from unittest.mock import Mock, patch

import pytest
from langsmith import Client
from pydantic import ValidationError

from backend.llm import LocalLlm
from core.monitor.backend.quiz_models import (
    Dataset,
    Question,
    Result,
    initial_library,
    score_answer,
)
from core.monitor.quiz_eval import evaluate_dataset


def _sample() -> Dataset:
    return Dataset(
        id="demo",
        name="模拟开发问题",
        questions=[
            Question(
                id="q1",
                category="定位",
                question="如何定位异常？",
                answer="唯一参考：核对编号、时间、版本。",
                keywords=["请求ID|编号", "时间", "版本"],
                source="保密来源",
            ),
            Question(id="q2", category="进度", question="当前处于哪个阶段？", answer="开发 A 组"),
        ],
    )


def test_initial_development_set_has_sources_and_consistent_rules() -> None:
    (bank,) = initial_library().banks
    assert bank.id == "jobpilot-dev"
    assert len(bank.questions) >= 16
    for item in bank.questions:
        assert item.source and item.keywords
        assert score_answer(item, item.answer) == (1.0, [])


def test_partial_exact_and_equivalent_matching() -> None:
    first, second = _sample().questions
    assert score_answer(first, "请求ＩＤ与时间") == (2 / 3, ["版本"])
    assert score_answer(first, "版本 编号 时间") == (1.0, [])
    assert score_answer(second, "开发ａ组") == (1.0, [])
    assert score_answer(second, "开发a组和其他组") == (0.0, [])
    with pytest.raises(ValidationError):
        Result(
            **first.model_dump(), actual="不知道", passed=True, score=1, missing=[], elapsed_ms=1
        )


@pytest.mark.parametrize("groups", [[" "], ["编号|"], ["编号", "序号|编号"], ["a", "Ａ"]])
def test_ambiguous_rules_fail(groups: list[str]) -> None:
    with pytest.raises(ValidationError):
        Question(id="q", category="测试", question="问题", answer="答案", keywords=groups)


def test_only_questions_reach_model_and_no_telemetry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    calls: list[int] = []
    bank = _sample()
    model = Mock(side_effect=["核对编号和时间。", "开发a组"])
    with (
        patch("core.monitor.quiz_eval.open_llm", return_value=nullcontext(Mock(invoke=model))),
        patch("requests.sessions.Session.send", side_effect=AssertionError("HTTP")) as send,
        patch.object(socket.socket, "connect", side_effect=AssertionError("TCP")) as connect,
        patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS")) as resolve,
    ):
        record = evaluate_dataset(bank, 3, calls.append)
        send.assert_not_called()
        connect.assert_not_called()
        resolve.assert_not_called()
    assert calls == [1, 2]
    assert [call.args for call in model.call_args_list] == [(q.question,) for q in bank.questions]
    assert "唯一参考" not in str(model.call_args_list)
    assert "保密来源" not in str(model.call_args_list)
    assert "请求ID" not in str(model.call_args_list)
    assert record.revision == 3
    assert [(r.passed, r.score, r.missing) for r in record.results] == [
        (False, 2 / 3, ["版本"]),
        (True, 1, []),
    ]
    assert record.results[0].actual == "核对编号和时间。"
    assert record.results[0].answer == bank.questions[0].answer


def test_no_retry_or_false_failure_on_inference_error() -> None:
    with (
        patch.object(LocalLlm, "invoke", side_effect=RuntimeError("模型故障")) as model,
        patch.object(Client, "evaluate") as sdk,
        pytest.raises(RuntimeError),
    ):
        evaluate_dataset(_sample(), 1, Mock())
    model.assert_called_once()
    sdk.assert_not_called()


def test_missing_and_unverified_scores_are_not_recorded() -> None:
    with (
        patch.object(LocalLlm, "invoke", return_value="模拟回答"),
        patch.object(Client, "evaluate", return_value=[]) as sdk,
        pytest.raises(ValueError, match="缺少结果"),
    ):
        evaluate_dataset(_sample(), 1, Mock())
    assert sdk.call_args.kwargs["upload_runs"] is False
    assert sdk.call_args.kwargs["disable_evaluator_tracing"] is True
    example = sdk.call_args.kwargs["data"][0]
    row = {
        "example": example,
        "run": Mock(error=None, outputs={"answer": "模拟回答"}),
        "evaluation_results": {"results": [Mock(key="coverage", score=1)]},
    }
    with (
        patch.object(LocalLlm, "invoke", return_value="模拟回答"),
        patch.object(Client, "evaluate", return_value=[row]),
        pytest.raises(ValueError, match="分数"),
    ):
        evaluate_dataset(_sample(), 1, Mock())
