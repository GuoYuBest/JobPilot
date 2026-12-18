"""中文题库、离线判分及回答与评分标准的隔离。"""

import re
import socket
from collections import Counter
from contextlib import nullcontext
from unittest.mock import Mock, patch

import pytest
from langsmith import Client
from pydantic import ValidationError

from backend.llm import LocalLlm
from workbench.evaluation.quiz_eval import evaluate_dataset
from workbench.evaluation.quiz_models import (
    Comparison,
    Dataset,
    Question,
    Result,
    initial_library,
    normalized,
    score_answer,
)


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
    bank = initial_library().banks[-1]
    assert bank.id == "jobpilot-dev"
    assert len(bank.questions) >= 16
    for item in bank.questions:
        assert item.source and item.keywords
        assert score_answer(item, item.answer) == (1.0, [])


def test_development_only_task_sets_and_reference_answers() -> None:
    tasks = initial_library().banks[:-1]
    assert [bank.id for bank in tasks] == [
        "p0-intent",
        "p0-requirements",
        "p0-summary",
        "p0-routing",
        "p1-risk",
        "p1-logs",
        "p1-retrieval",
        "p1-examples",
    ]
    assert len({q.id for bank in tasks for q in bank.questions}) == 160
    assert len({normalized(q.question) for bank in tasks for q in bank.questions}) == 160
    for bank in tasks:
        assert bank.name.startswith(bank.id[:2].upper())
        assert Counter(q.category for q in bank.questions) == {
            "正常案例": 8,
            "负面案例": 6,
            "边界与歧义案例": 4,
            "对抗性案例": 2,
        }
        assert all(q.source.startswith("模拟·开发·") for q in bank.questions)
        assert not re.search(
            "求职|投递|面试|问候|简历|岗位|招聘|应聘|履历|职位", bank.model_dump_json()
        )
        for question in bank.questions:
            assert score_answer(question, question.answer) == (1.0, []), question.id
            assert score_answer(question, "无关内容")[0] == 0, question.id
            if bank.id in {"p0-intent", "p0-routing", "p1-risk"}:
                assert not question.keywords
                assert score_answer(question, "不是" + question.answer)[0] == 0
            if question.keywords:
                for other in bank.questions:
                    if other.id != question.id:
                        assert score_answer(question, other.answer)[0] < 1, (question.id, other.id)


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
        patch(
            "workbench.evaluation.quiz_eval.open_llm", return_value=nullcontext(Mock(invoke=model))
        ),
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
    assert record.prompt_version == 2
    assert all("按题目要求的格式" in call.kwargs["system"] for call in model.call_args_list)
    assert [(r.passed, r.score, r.missing) for r in record.results] == [
        (False, 2 / 3, ["版本"]),
        (True, 1, []),
    ]
    assert record.results[0].actual == "核对编号和时间。"
    assert record.results[0].answer == bank.questions[0].answer


def test_local_comparison_overrides_only_model_and_keeps_defaults() -> None:
    from backend.config import get_settings

    settings = get_settings()
    original_model = settings.llm.model
    profile = Comparison(id="batch1", model="test:9b")
    with patch(
        "workbench.evaluation.quiz_eval.open_llm",
        return_value=nullcontext(Mock(invoke=Mock(side_effect=["编号 时间", "开发 A 组"]))),
    ) as client:
        result = evaluate_dataset(_sample(), 2, Mock(), comparison=profile)
    used = client.call_args.args[0].llm
    assert used.model == result.model == profile.model
    assert result.comparison_id == profile.id
    assert used.model_copy(update={"model": original_model}) == settings.llm
    assert get_settings().llm.model == original_model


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
