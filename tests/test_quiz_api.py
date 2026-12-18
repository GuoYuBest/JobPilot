"""使用临时目录、合成题目和模拟答题器验证中文评测闭环。"""

import json
import logging
import sqlite3
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from workbench.evaluation import quiz_store
from workbench.evaluation.install_datasets import install_datasets
from workbench.evaluation.quiz_models import (
    Comparison,
    Dataset,
    JudgeGrade,
    JudgeReport,
    Library,
    Question,
    Result,
    Run,
)
from workbench.evaluation.quiz_store import ActiveRun, RunHistory
from workbench.monitor.backend.monitor_api import create_app

_ORIGIN = "http://127.0.0.1:8765"
_HEADERS = {"Sec-Fetch-Site": "same-origin", "Origin": _ORIGIN}
_BANK = "/api/datasets"
_PREVIEW = "/api/datasets/preview"
_RUNS = "/api/quiz-runs"
_DELETE = "/api/quiz-comparisons/delete"
_REQUEST = {"bank_id": "test", "revision": 1}
_RUNNER = "workbench.evaluation.quiz_eval.evaluate_dataset"


def _library() -> Library:
    q = Question(id="one", category="边界", question="读取失败时怎么办？", answer="提示失败")
    return Library(revision=1, banks=[Dataset(id="test", name="模拟题", questions=[q])])


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(quiz_store, "initial_library", _library)
    with TestClient(create_app(tmp_path), base_url=_ORIGIN, headers=_HEADERS) as browser:
        yield browser


@pytest.mark.parametrize("path", [_BANK, _PREVIEW, _RUNS, _DELETE])
def test_require_same_origin_and_json(path: str, tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path), base_url=_ORIGIN) as browser:
        assert browser.get(path).status_code == 403
        for fields in (
            {"Sec-Fetch-Site": "same-origin"},
            {"Sec-Fetch-Site": "cross-site", "Origin": _ORIGIN},
            {**_HEADERS, "Origin": "http://localhost:8765"},
            {**_HEADERS, "Host": "other.invalid"},
        ):
            assert browser.post(path, headers=fields, json={}).status_code == 403
        doubled = [*_HEADERS.items(), ("Sec-Fetch-Site", "same-origin")]
        assert browser.post(path, headers=doubled, json={}).status_code == 403
        assert browser.post(path, headers=_HEADERS, content=b"{}").status_code == 415
        assert browser.post(path + "?x=0", headers=_HEADERS, json={}).status_code == 400
        assert browser.post(path, headers=_HEADERS, json={"path": "bad"}).status_code == 422
    assert not list(tmp_path.iterdir())


def test_preview_and_replace_are_separate_and_revision_checked(
    client: TestClient, tmp_path: Path
) -> None:
    imported = {
        "inputs": {"question": "怎样保留进度？", "secret": "不应导入"},
        "outputs": {"answer": "保存后再恢复"},
        "metadata": {"category": "恢复", "keywords": ["保存|记录", "恢复"], "source": "虚构"},
        "id": "untrusted",
    }
    preview = client.post(_PREVIEW, json={"format": "jsonl", "text": json.dumps(imported)})
    assert preview.status_code == 200
    assert "不应导入" not in preview.text
    question = Question.model_validate(preview.json()["questions"][0])
    assert question.id != "untrusted"
    assert question.category == "恢复" and question.keywords == ["保存|记录", "恢复"]
    assert question.source == "虚构"
    assert not list(tmp_path.iterdir())
    before = client.get(_BANK).json()
    before["banks"].append({"id": "added", "name": "新库", **preview.json()})
    response = client.post(_BANK, json=before)
    assert response.status_code == 200
    assert response.json() == before | {"revision": 2}
    assert client.post(_BANK, json=before).status_code == 409
    edited = response.json()
    edited["banks"][0]["questions"] = []
    edited["banks"][1]["questions"][0]["answer"] = "修订答案"
    updated = client.post(_BANK, json=edited).json()
    assert updated == edited | {"revision": 3}
    assert client.post(_RUNS, json=_REQUEST | {"revision": 3}).status_code == 409
    assert client.post(_RUNS, json=_REQUEST).status_code == 409
    with TestClient(create_app(tmp_path), base_url=_ORIGIN, headers=_HEADERS) as restart:
        assert restart.get(_BANK).json() == updated
        assert restart.post(_BANK, json={"revision": 3, "banks": []}).status_code == 200
    assert client.get(_BANK).json() == {"revision": 4, "banks": []}


def test_csv_and_json_import(client: TestClient) -> None:
    csv = (
        "\ufeff分类,题目,标准答案,评分要点,来源\r\n"
        '状态,"如何检查,遇错呢？","核对\n再提示",核对；提示,示例'
    )
    response = client.post(_PREVIEW, json={"format": "csv", "text": csv})
    assert response.status_code == 200
    row = response.json()["questions"][0]
    assert row["keywords"] == ["核对", "提示"] and row["answer"] == "核对\n再提示"
    for data in ([row], {"name": "样本", "questions": [row]}):
        reply = client.post(_PREVIEW, json={"format": "json", "text": json.dumps(data)})
        item = reply.json()["questions"][0]
        assert row["id"] != item["id"]
        assert row == item | {"id": row["id"]}
    english = "question,answer,keywords\n虚构问题,虚构回答,虚构;回答"
    reply = client.post(_PREVIEW, json={"format": "csv", "text": english})
    assert reply.json()["questions"][0]["category"] == "自定义"


def test_preview_full_bank_of_long_chinese_examples(client: TestClient) -> None:
    example = {
        "outputs": {"answer": "答" * 2000},
        "metadata": {
            "category": "类" * 32,
            "source": "源" * 120,
            "keywords": ["词" * 78 + str(i) for i in range(12)],
        },
    }
    text = "\n".join(
        json.dumps({**example, "inputs": {"question": "题" * 997 + str(i)}}, ensure_ascii=False)
        for i in range(200)
    )
    assert len(text.encode()) > 2 * 1024 * 1024
    preview = client.post(_PREVIEW, json={"format": "jsonl", "text": text})
    assert preview.status_code == 200
    questions = preview.json()["questions"]
    assert len(questions) == 200 and questions[-1]["answer"] == "答" * 2000


@pytest.mark.parametrize(
    ("kind", "text", "line"),
    [
        ("csv", "题目,标准答案\n问题,答案\n私密原文", 3),
        ("csv", "题目,题目,标准答案\n私密原文,标题,答案", 1),
        ("jsonl", '{"question":"中文","answer":"示例"}\n私密原文', 2),
        ("jsonl", '{"question":"中文","question":"私密原文","answer":"示例"}', 1),
        ("jsonl", '{"question":"私密原文","answer":"only english"}', 1),
        ("json", "[]", 1),
        ("json", '[{"inputs":{"question":"私密原文"},"outputs":null}]', 1),
        (
            "json",
            '[{"题目":"测试Ａ","标准答案":"答案"},{"题目":"测试 a","标准答案":"私密原文"}]',
            2,
        ),
        ("json", '[{"题目":"私密原文","标准答案":"答案","评分要点":"答案|"}]', 1),
        ("json", '[{"题目":"私密原文","标准答案":"答案","评分要点":["保存；核对"]}]', 1),
        ("json", '[{"题目":"私密原文","标准答案":"答案","评分要点":["保存\\n核对"]}]', 1),
    ],
)
def test_preview_rejects_whole_batch_without_echoing(
    client: TestClient, kind: str, text: str, line: int, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="uvicorn.monitor"):
        reply = client.post(_PREVIEW, json={"format": kind, "text": text})
    assert reply.status_code == 422
    assert f"第 {line} 行" in reply.json()["detail"]
    assert "私密原文" not in reply.text + caplog.text
    assert client.get(_BANK).json() == _library().model_dump()


def test_size_invalid_update_and_corrupt_storage(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = client.get(_BANK).json()
    bad = client.get(_BANK).json()
    bad["banks"][0]["questions"] *= 2
    assert client.post(_BANK, json=bad).status_code == 422
    assert client.get(_BANK).json() == before
    monkeypatch.setattr("workbench.monitor.backend.quiz_api._MAX_FILE", 10)
    assert client.post(_PREVIEW, json={"format": "json", "text": "中" * 4}).status_code == 413
    monkeypatch.setattr("workbench.monitor.backend.quiz_api._MAX_BODY", 4)
    assert client.post(_RUNS, json=_REQUEST).status_code == 413
    (tmp_path / "quiz.sqlite3").write_bytes(b"invalid-db-data-and-private-material")
    reply = client.get(_BANK)
    assert reply.status_code == 503 and "private-material" not in reply.text


def test_racing_updates_only_commit_once(client: TestClient) -> None:
    snapshot = client.get(_BANK).json()
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(lambda _: client.post(_BANK, json=snapshot).status_code, range(2)))
    assert sorted(replies) == [200, 409]
    assert client.get(_BANK).json()["revision"] == 2


def _evaluate(bank: Dataset, revision: int, progress: Callable[[int], None]) -> Run:
    progress(1)
    return Run(
        id=uuid4().hex,
        bank_id=bank.id,
        bank_name=bank.name,
        revision=revision,
        started="2026-01-01T00:00:00Z",
        elapsed_ms=10,
        model="mock",
        sdk_version="mock",
        results=[
            Result(
                **bank.questions[0].model_dump(),
                actual="未答对",
                passed=False,
                score=0,
                missing=[],
                elapsed_ms=9,
            )
        ],
    )


def _finished(client: TestClient) -> RunHistory:
    deadline = monotonic() + 5
    while monotonic() < deadline:
        response = client.get(_RUNS)
        assert response.status_code == 200
        history = RunHistory.model_validate(response.json())
        if history.active is None:
            return history
        sleep(0.01)
    raise AssertionError("模拟任务未正常结束")


def test_run_is_exclusive_across_services_and_history_survives_edits(
    client: TestClient, tmp_path: Path
) -> None:
    started = Event()
    finish = Event()

    def evaluate(bank: Dataset, revision: int, progress: Callable[[int], None]) -> Run:
        run = _evaluate(bank, revision, progress)
        started.set()
        assert finish.wait(5)
        return run

    with (
        patch(_RUNNER, side_effect=evaluate) as runner,
        TestClient(create_app(tmp_path), base_url=_ORIGIN, headers=_HEADERS) as second,
    ):
        try:
            reply = client.post(_RUNS, json=_REQUEST)
            assert reply.status_code == 202
            assert reply.json()["active"] == {"bank_id": "test", "done": 0, "total": 1}
            assert started.wait(3)
            assert second.get(_RUNS).json()["active"]["done"] == 1
            assert second.post(_RUNS, json=_REQUEST).status_code == 409
            assert second.post(_BANK, json=_library().model_dump()).status_code == 409
            assert runner.call_count == 1
        finally:
            finish.set()
        history = _finished(second)
        assert history.error is None and len(history.runs) == 1
        assert not history.runs[0].results[0].passed
        assert client.post(_BANK, json={"revision": 1, "banks": []}).status_code == 200
        assert history == _finished(client)


def test_run_failure_and_interrupted_worker(
    client: TestClient, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with patch(_RUNNER, side_effect=RuntimeError("模拟私密内容")):
        assert client.post(_RUNS, json=_REQUEST).status_code == 202
        outcome = _finished(client)
    assert outcome.error and "Ollama" in outcome.error and not outcome.runs
    assert "模拟私密内容" not in outcome.error + caplog.text
    assert "评测失败" in caplog.text
    stale = ActiveRun(bank_id="test", done=0, total=1)
    with closing(sqlite3.connect(tmp_path / "quiz.sqlite3")) as db, db:
        db.execute("UPDATE activity SET progress=?, error=NULL", (stale.model_dump_json(),))
    interrupted = _finished(client)
    assert interrupted.error and "中断" in interrupted.error and not interrupted.runs


def test_install_is_explicit_idempotent_and_preserves_custom_banks(
    client: TestClient, tmp_path: Path
) -> None:
    before = client.get(_BANK).json()
    assert len(before["banks"]) == 1
    assert install_datasets(tmp_path) == 8
    updated = client.get(_BANK).json()
    assert updated["revision"] == 2 and updated["banks"][-1] == before["banks"][0]
    updated["banks"][0]["name"] = "用户已改名"
    updated["banks"][1]["id"] = "same-name"
    updated["banks"][2]["questions"][0]["answer"] = "手动修订的答案"
    custom = client.post(_BANK, json=updated).json()
    assert install_datasets(tmp_path) == 0
    assert client.get(_BANK).json() == custom


def test_install_cannot_partially_replace_a_full_library(
    client: TestClient, tmp_path: Path
) -> None:
    full = {
        "revision": 1,
        "banks": [{"id": str(i), "name": f"用户题库{i}", "questions": []} for i in range(20)],
    }
    original = client.post(_BANK, json=full).json()
    with pytest.raises(ValidationError):
        install_datasets(tmp_path)
    assert client.get(_BANK).json() == original


def test_ten_latest_runs_and_last_baseline_for_other_banks(client: TestClient) -> None:
    library = client.get(_BANK).json()
    library["banks"].append({**library["banks"][0], "id": "other", "name": "其他任务"})
    revision = client.post(_BANK, json=library).json()["revision"]
    ids: list[str] = []
    with patch(_RUNNER, side_effect=_evaluate):
        assert (
            client.post(_RUNS, json={"bank_id": "other", "revision": revision}).status_code == 202
        )
        baseline = _finished(client).runs[0]
        for _ in range(11):
            assert client.post(_RUNS, json=_REQUEST | {"revision": revision}).status_code == 202
            history = _finished(client)
            assert history.error is None
            ids.insert(0, history.runs[0].id)
        assert [run.id for run in history.runs] == [*ids[:10], baseline.id]
        single = client.post(_BANK, json=_library().model_dump() | {"revision": revision}).json()
        assert (
            client.post(_RUNS, json=_REQUEST | {"revision": single["revision"]}).status_code == 202
        )
        remaining = _finished(client).runs
        assert len(remaining) == 10 and all(run.bank_id == "test" for run in remaining)


def test_mismatched_question_cannot_replace_completed_run(client: TestClient) -> None:
    def mismatch(bank: Dataset, revision: int, progress: Callable[[int], None]) -> Run:
        run = _evaluate(bank, revision, progress)
        run.results[0].question = "被替换的题目"
        return run

    with patch(_RUNNER, side_effect=_evaluate):
        assert client.post(_RUNS, json=_REQUEST).status_code == 202
        original = _finished(client)
        assert len(original.runs) == 1
    with patch(_RUNNER, side_effect=mismatch):
        assert client.post(_RUNS, json=_REQUEST).status_code == 202
        latest = _finished(client)
    assert latest.error and latest.runs == original.runs


def _compare(
    bank: Dataset, revision: int, progress: Callable[[int], None], *, comparison: Comparison
) -> Run:
    run = _evaluate(bank, revision, progress)
    run.comparison_id = comparison.id
    run.model = comparison.model
    return run


def test_comparison_keeps_ordinary_history_and_rejects_web_model_selection(
    client: TestClient, tmp_path: Path
) -> None:
    for key in ("model", "comparison_id", "comparison"):
        assert client.post(_RUNS, json=_REQUEST | {key: "demo"}).status_code == 422
    with patch(_RUNNER, side_effect=_evaluate):
        assert client.post(_RUNS, json=_REQUEST).status_code == 202
        original = _finished(client).runs[0]
    assert original.comparison_id is None

    with patch(_RUNNER, side_effect=_compare):
        for n in range(25):
            target = Comparison(id=f"round{n}", model=f"model:{n}")
            quiz_store.start_run(tmp_path, "test", 1, comparison=target)
            state = _finished(client)
            assert not state.error
            assert state.runs[0].comparison_id == target.id
            assert state.runs[0].model == target.model
    assert state.runs[-1] == original
    assert [run.comparison_id for run in state.runs[:-1]] == [f"round{n}" for n in range(24, 0, -1)]
    with patch(_RUNNER, side_effect=lambda *args, **kwargs: _evaluate(*args)):
        quiz_store.start_run(tmp_path, "test", 1, comparison=target)
        failed = _finished(client)
        assert failed.error and failed.runs == state.runs


@pytest.fixture
def deletion(client: TestClient, tmp_path: Path) -> dict[str, object]:
    run = _evaluate(_library().banks[0], 1, lambda _: None)
    run.results[0].keywords = ["提示失败"]
    run.results[0].missing = ["提示失败"]
    report = JudgeReport(
        model="mock",
        version=1,
        started=run.started,
        elapsed_ms=10,
        results=[JudgeGrade(id="one", score=0, reason="答错", evidence="未答对")],
    )
    assert client.get(_BANK).status_code == 200
    with closing(sqlite3.connect(tmp_path / "quiz.sqlite3")) as db, db:
        for key, group in (("older", "older"), ("ordinary", None)):
            item = run.model_copy(update={"id": key, "comparison_id": group, "model": "qwen:4b"})
            db.execute("INSERT INTO quiz_runs(result) VALUES(?)", (item.model_dump_json(),))
        for i, model in enumerate(("qwen:4b", "qwen:9b", "gemma:12b")):
            for j in range(8):
                item = run.model_copy(
                    update={
                        "id": f"answer-{i}-{j}",
                        "comparison_id": "current",
                        "model": model,
                        "bank_id": f"p0-bank{j}",
                        "judge": report if i == 2 or j == 0 else None,
                    }
                )
                db.execute("INSERT INTO quiz_runs(result) VALUES(?)", (item.model_dump_json(),))
    return _delete_request(_finished(client), "qwen:4b")


def _delete_request(history: RunHistory, model: str) -> dict[str, object]:
    runs = [run for run in history.runs if run.comparison_id == "current" and run.model == model]
    return {
        "comparison_id": "current",
        "model": model,
        "run_ids": [run.id for run in runs],
        "judged_run_ids": [run.id for run in runs if run.judge],
        "confirm_delete": True,
    }


def test_delete_only_confirmed_comparison_once(
    client: TestClient, deletion: dict[str, object], tmp_path: Path
) -> None:
    before = _finished(client)
    assert before.comparison_size is None
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(lambda _: client.post(_DELETE, json=deletion), range(2)))
    success, conflict = sorted(replies, key=lambda response: response.status_code)
    assert success.status_code == 200 and success.json() == {
        "comparison_id": "current",
        "model": "qwen:4b",
        "deleted": 8,
    }
    assert conflict.status_code == 409
    with TestClient(create_app(tmp_path), base_url=_ORIGIN, headers=_HEADERS) as restarted:
        first = _finished(restarted)
        untouched = [run for run in before.runs if run.comparison_id != "current"]
        assert first.comparison_size == 16
        assert first.runs == [run for run in before.runs if run.model != "qwen:4b"] + untouched
        assert restarted.post(_DELETE, json=_delete_request(first, "qwen:9b")).status_code == 200
    with TestClient(create_app(tmp_path), base_url=_ORIGIN, headers=_HEADERS) as restarted:
        last = _finished(restarted)
        assert last.comparison_size == 8
        assert last.runs == [run for run in before.runs if run.model == "gemma:12b"] + untouched
        assert all(run.judge for run in last.runs[:8])
        assert restarted.post(_DELETE, json=_delete_request(last, "gemma:12b")).status_code == 200
        assert _finished(restarted) == RunHistory(active=None, error=None, runs=untouched)
        assert restarted.get(_BANK).json() == _library().model_dump()


def test_delete_requires_current_snapshot_and_confirmation(
    client: TestClient, deletion: dict[str, object]
) -> None:
    before = _finished(client)
    invalid: list[dict[str, object]] = [
        {"confirm_delete": 1},
        {"confirm_delete": False},
        {"run_ids": []},
        {"run_ids": ["b"] * 8},
        {"run_ids": [f"answer-{i}-{j}" for i in range(3) for j in range(8)]},
        {"judged_run_ids": ["c", "c"]},
        {"model": " "},
        {"extra": "forbidden"},
    ]
    for change in invalid:
        assert client.post(_DELETE, json=deletion | change).status_code == 422
    for key in deletion:
        incomplete = {k: v for k, v in deletion.items() if key != k}
        assert client.post(_DELETE, json=incomplete).status_code == 422
    assert client.post(_DELETE, json={"extra": "x" * 4096}).status_code == 413
    stale: list[dict[str, object]] = [
        {"comparison_id": "older"},
        {"model": "qwen:9b"},
        {"model": "unknown"},
        {"judged_run_ids": []},
        {"judged_run_ids": ["answer-1-0"]},
        {"run_ids": ["ordinary", *(f"answer-0-{i}" for i in range(1, 8))]},
    ]
    for change in stale:
        assert client.post(_DELETE, json=deletion | change).status_code == 409
    assert _finished(client) == before


@pytest.mark.parametrize("remaining", [8, 16])
def test_incomplete_comparison_cannot_be_deleted(
    client: TestClient, deletion: dict[str, object], tmp_path: Path, remaining: int
) -> None:
    with closing(sqlite3.connect(tmp_path / "quiz.sqlite3")) as db, db:
        db.execute("DELETE FROM quiz_runs WHERE seq > ?", (remaining + 2,))
    before = _finished(client)
    assert before.comparison_size is None
    assert client.post(_DELETE, json=deletion).status_code == 409
    assert _finished(client) == before


def test_reduced_size_survives_ordinary_runs_but_not_new_comparison(
    client: TestClient, deletion: dict[str, object], tmp_path: Path
) -> None:
    assert client.post(_DELETE, json=deletion).status_code == 200
    with patch(_RUNNER, side_effect=_evaluate):
        assert client.post(_RUNS, json=_REQUEST).json()["comparison_size"] == 16
        retained = _finished(client)
    assert retained.comparison_size == 16
    comparison = Comparison(id="next", model="qwen:4b")
    with patch(_RUNNER, side_effect=_compare):
        quiz_store.start_run(tmp_path, "test", 1, comparison=comparison)
        current = _finished(client)
    assert current.runs[0].comparison_id == comparison.id and current.comparison_size is None
    assert client.post(_DELETE, json=_delete_request(retained, "qwen:9b")).status_code == 409
    with closing(sqlite3.connect(tmp_path / "quiz.sqlite3")) as db:
        assert not db.execute("SELECT * FROM comparison_remainder").fetchall()


def test_delete_rejects_busy_and_rolls_back_partial_write(
    client: TestClient, deletion: dict[str, object], tmp_path: Path
) -> None:
    before = _finished(client)
    active = ActiveRun(bank_id="p0-bank1", done=0, total=1, judge_run_id="answer-0-1")
    with closing(sqlite3.connect(tmp_path / "quiz.sqlite3")) as db:
        with closing(sqlite3.connect(tmp_path / "quiz-worker.sqlite3")) as lease:
            lease.execute("BEGIN IMMEDIATE")
            with db:
                db.execute(
                    "INSERT INTO activity(id, progress) VALUES(1,?)", (active.model_dump_json(),)
                )
            assert client.post(_DELETE, json=deletion).status_code == 409
            assert client.get(_RUNS).json()["active"] == active.model_dump()
        with db:
            db.execute("DELETE FROM activity")
            db.execute("""CREATE TRIGGER skip_one BEFORE DELETE ON quiz_runs
                          WHEN OLD.seq=3 BEGIN SELECT RAISE(IGNORE); END""")
        assert client.post(_DELETE, json=deletion).status_code == 503
    assert _finished(client) == before
