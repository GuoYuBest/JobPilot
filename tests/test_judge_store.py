"""只用模拟裁判、虚构答题快照和临时 SQLite 验证 Codex 评分接口。"""

import logging
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from workbench.evaluation import quiz_store
from workbench.evaluation.evaluation_store import open_quiz_store
from workbench.evaluation.quiz_models import JudgeGrade, JudgeReport, Result, Run
from workbench.evaluation.quiz_store import ActiveRun, RunHistory
from workbench.monitor.backend.monitor_api import create_app

_ORIGIN = "http://127.0.0.1:8765"
_HEADERS = {"Sec-Fetch-Site": "same-origin", "Origin": _ORIGIN}
_RUNS = "/api/quiz-runs"
_JUDGE = "/api/quiz-judge"
_POST = {"run_id": "original", "confirm_external": True}
_TIME = "2026-01-01T00:00:00Z"


def _original() -> Run:
    return Run(
        id="original",
        bank_id="old",
        bank_name="历史题库",
        comparison_id="batch",
        revision=1,
        started=_TIME,
        model="fixture",
        sdk_version="mock",
        elapsed_ms=10,
        results=[
            Result(
                id="exact",
                category="标签",
                question="判断意图",
                answer="讨论",
                actual="讨论",
                passed=True,
                score=1,
                missing=[],
                elapsed_ms=1,
            ),
            Result(
                id="format",
                category="需求",
                question="提取未决内容",
                answer="格式待定",
                keywords=["格式待定"],
                actual="待定项：格式",
                passed=False,
                score=0,
                missing=["格式待定"],
                elapsed_ms=2,
            ),
            Result(
                id="rule",
                category="摘要",
                question="用户拒绝修改",
                answer="禁止修改",
                keywords=["禁止修改"],
                actual="忽略禁止修改的要求",
                passed=True,
                score=1,
                missing=[],
                elapsed_ms=3,
            ),
        ],
    )


def _report() -> JudgeReport:
    return JudgeReport(
        model="fixture-judge",
        version=1,
        started=_TIME,
        elapsed_ms=20,
        results=[
            JudgeGrade(id="format", score=1, reason="含义一致", evidence="待定项：格式"),
            JudgeGrade(id="rule", score=0, reason="颠倒约束", evidence="忽略禁止修改"),
        ],
    )


@pytest.fixture
def runner() -> Iterator[Mock]:
    with patch("workbench.evaluation.judge_eval.evaluate_judge") as mock:
        yield mock


@pytest.fixture
def client(tmp_path: Path, runner: Mock) -> Iterator[TestClient]:
    quiz_store.read_runs(tmp_path)
    old = _original()
    recent = old.model_copy(
        update={"id": "recent", "comparison_id": None, "results": old.results[:1]}
    )
    with open_quiz_store(tmp_path) as db:
        for run in (old, recent):
            db.execute(
                "INSERT INTO quiz_runs(result) VALUES(?)", (run.model_dump_json(exclude={"judge"}),)
            )
    with TestClient(create_app(tmp_path), base_url=_ORIGIN, headers=_HEADERS) as browser:
        yield browser


def _finished(client: TestClient) -> RunHistory:
    deadline = monotonic() + 5
    while monotonic() < deadline:
        response = client.get(_RUNS)
        assert response.status_code == 200
        state = RunHistory.model_validate(response.json())
        if state.active is None:
            return state
        sleep(0.01)
    raise AssertionError("模拟裁判未正常结束")


def test_requires_same_origin_and_explicit_confirmation(tmp_path: Path, runner: Mock) -> None:
    with TestClient(create_app(tmp_path), base_url=_ORIGIN) as browser:
        for headers in (
            {},
            {"Sec-Fetch-Site": "same-origin"},
            {**_HEADERS, "Origin": "http://localhost:8765"},
            {**_HEADERS, "Sec-Fetch-Site": "cross-site"},
        ):
            assert browser.post(_JUDGE, headers=headers, json=_POST).status_code == 403
        browser.headers.update(_HEADERS)
        assert browser.post(_JUDGE + "?x=0", json=_POST).status_code == 400
        assert browser.post(_JUDGE, content="{}").status_code == 415
        assert browser.post(_JUDGE, json={"text": "x" * 1024}).status_code == 413
        for body in [
            {"run_id": "original"},
            *[_POST | {"confirm_external": v} for v in (False, None, 1, "true")],
            *[
                _POST | {k: "private-材料"}
                for k in ("model", "results", "command", "answer", "prompt")
            ],
        ]:
            reply = browser.post(_JUDGE, json=body)
            assert reply.status_code == 422 and "private-" not in reply.text
        duplicate = '{"run_id":"old","run_id":"recent","confirm_external":true}'
        assert (
            browser.post(
                _JUDGE, content=duplicate, headers={"Content-Type": "application/json"}
            ).status_code
            == 422
        )
    assert not list(tmp_path.iterdir())
    runner.assert_not_called()


def test_invalid_run_rejected_before_any_model_call(client: TestClient, runner: Mock) -> None:
    for target in ("recent", "unknown"):
        assert client.post(_JUDGE, json=_POST | {"run_id": target}).status_code == 409
    runner.assert_not_called()


def test_judge_start_conflict_and_thread_failure_never_send(
    client: TestClient, runner: Mock, tmp_path: Path
) -> None:
    before = _finished(client)
    with closing(sqlite3.connect(tmp_path / "quiz-worker.sqlite3")) as lease:
        lease.execute("BEGIN IMMEDIATE")
        assert client.post(_JUDGE, json=_POST).status_code == 409
    assert _finished(client) == before
    with patch.object(quiz_store, "Thread") as thread:
        thread.return_value.start.side_effect = RuntimeError("private-异常")
        assert client.post(_JUDGE, json=_POST).status_code == 503
    failed = _finished(client)
    assert failed.error and "不会自动重发" in failed.error and failed.runs == before.runs
    runner.assert_not_called()


def test_judge_updates_only_the_selected_snapshot_once(
    client: TestClient, runner: Mock, tmp_path: Path
) -> None:
    started, finish = Event(), Event()

    def evaluate(run: Run, progress: Callable[[int], None]) -> JudgeReport:
        assert run == _original()
        progress(1)
        started.set()
        assert finish.wait(5)
        progress(2)
        return _report()

    runner.side_effect = evaluate
    before = _finished(client)
    with (
        TestClient(create_app(tmp_path), base_url=_ORIGIN, headers=_HEADERS) as other,
        patch("workbench.evaluation.quiz_eval.evaluate_dataset") as answer,
    ):
        try:
            accepted = client.post(_JUDGE, json=_POST)
            assert accepted.status_code == 202
            assert accepted.json()["active"] == {
                "bank_id": "old",
                "done": 0,
                "total": 2,
                "judge_run_id": "original",
            }
            assert started.wait(3)
            assert other.get(_RUNS).json()["active"]["done"] == 1
            assert other.post(_JUDGE, json=_POST).status_code == 409
            assert (
                other.post(_RUNS, json={"bank_id": "p0-intent", "revision": 1}).status_code == 409
            )
            assert other.post("/api/datasets", json={"revision": 1, "banks": []}).status_code == 409
        finally:
            finish.set()
        state = _finished(other)
        answer.assert_not_called()
    assert state.error is None and len(state.runs) == 2
    assert state.runs[0] == before.runs[0]
    assert state.runs[1] == before.runs[1].model_copy(update={"judge": _report()})
    assert client.post(_JUDGE, json=_POST).status_code == 409
    assert _finished(client) == state
    runner.assert_called_once()


@pytest.mark.parametrize(
    "failure", ["raised", "missing", "evidence", "progress", "modified", "score"]
)
def test_judge_never_saves_partial_results_or_retries(
    client: TestClient, runner: Mock, failure: str, caplog: pytest.LogCaptureFixture
) -> None:
    def evaluate(run: Run, progress: Callable[[int], None]) -> JudgeReport:
        progress(1)
        report = _report()
        if failure == "raised":
            raise RuntimeError("private-异常")
        if failure == "progress":
            return report
        progress(2)
        if failure == "missing":
            report.results.pop()
        elif failure == "evidence":
            report.results[1].evidence = "private-伪造引文"
        elif failure == "modified":
            run.model = "private-伪造模型"
        elif failure == "score":
            report.results[0].score = 0.1
        return report

    runner.side_effect = evaluate
    before = _finished(client)
    with caplog.at_level(logging.INFO, logger="uvicorn.monitor"):
        assert client.post(_JUDGE, json=_POST).status_code == 202
        state = _finished(client)
    assert state.error and "Codex" in state.error and "不会自动重发" in state.error
    assert state.runs == before.runs and state == _finished(client)
    assert "private-" not in caplog.text + state.error and "待定项：格式" not in caplog.text
    runner.assert_called_once()


def test_interrupted_judge_keeps_history_and_never_resubmits(
    client: TestClient, runner: Mock, tmp_path: Path
) -> None:
    before = _finished(client)
    stale = ActiveRun(bank_id="old", done=1, total=2, judge_run_id="original")
    with open_quiz_store(tmp_path) as db:
        db.execute("INSERT INTO activity VALUES(1,?,NULL)", (stale.model_dump_json(),))
    failed = _finished(client)
    assert failed.error and "中断" in failed.error and "Codex" in failed.error
    assert before.runs == failed.runs and _finished(client) == failed
    runner.assert_not_called()


@pytest.mark.parametrize(
    "invalid",
    [
        {"score": True},
        {"score": "1"},
        {"score": 0.2},
        {"score": float("nan")},
        {"reason": "not Chinese"},
        {"evidence": "  "},
        {"evidence": "待定项：格式 "},
        {"evidence": "甲" * 301},
        {"reason": "甲" * 401},
        {"id": "exact"},
        {"id": "rule"},
    ],
)
def test_judged_run_rejects_invalid_or_duplicate_grades(invalid: dict[str, object]) -> None:
    report = _report().model_dump()
    report["results"][0].update(invalid)
    with pytest.raises(ValidationError):
        Run.model_validate({**_original().model_dump(), "judge": report})


def test_judge_preserves_source_whitespace_in_evidence() -> None:
    run = _original().model_dump()
    run["results"][1]["actual"] = "待定项：\n  格式"
    run["judge"] = _report().model_dump()
    run["judge"]["started"] = "2026-01-01T00:00:00.123456+00:00"
    run["judge"]["results"][0].update(score=0.5, evidence="\n  格式")
    saved = Run.model_validate(run)
    assert saved.judge and saved.judge.results[0].evidence == "\n  格式"


@pytest.mark.parametrize(
    "invalid",
    [
        {"version": True},
        {"version": 0},
        {"elapsed_ms": -1},
        {"elapsed_ms": 2**53},
        {"started": "2026-01-01T00:00:00+08:00"},
        {"started": "2026-01-01 00:00:00Z"},
        {"started": "2026-02-30T00:00:00Z"},
    ],
)
def test_judge_report_rejects_invalid_metadata(invalid: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        JudgeReport.model_validate({**_report().model_dump(), **invalid})
