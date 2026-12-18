"""自建 SWE 验收题。评分时复制到独立快照的 tests 目录，按题选择测试类。"""

import asyncio
import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict, ValidationError
from starlette.types import Message

from core.monitor.backend import quiz_store
from core.monitor.backend.quiz_api import create_quiz_router
from core.monitor.backend.quiz_models import Run


def _record(**changes: object) -> dict[str, object]:
    return {
        "id": "history",
        "bank_id": "default",
        "bank_name": "模拟题库",
        "revision": 2,
        "started": "2026-01-01T00:00:00Z",
        "model": "mock",
        "sdk_version": "1",
        "elapsed_ms": 8,
        "results": [
            {
                "id": "qa",
                "category": "正常",
                "question": "是否允许执行",
                "answer": "否",
                "actual": "否",
                "score": 1,
                "passed": True,
                "missing": [],
                "elapsed_ms": 5,
            }
        ],
        **changes,
    }


class TestPromptVersion:
    def test_legacy_record_writes_version_one(self) -> None:
        run = Run.model_validate_json(json.dumps(_record()))
        assert json.loads(run.model_dump_json())["prompt_version"] == 1

    def test_explicit_version_round_trip(self) -> None:
        for value in (1, 2, 37):
            run = Run.model_validate(_record(prompt_version=value))
            assert Run.model_validate_json(run.model_dump_json()).prompt_version == value

    def test_invalid_versions(self) -> None:
        for value in (0, -1, True, False, 1.0, 1.5, "1", None):
            with pytest.raises(ValidationError):
                Run.model_validate_json(json.dumps(_record(prompt_version=value)))

    def test_rejects_non_utc(self) -> None:
        with pytest.raises(ValidationError):
            Run.model_validate(_record(started="2026-01-01T08:00:00+08:00"))

    def test_rejects_duplicate_answers(self) -> None:
        run = Run.model_validate(_record())
        with pytest.raises(ValidationError):
            Run.model_validate(_record(results=run.results * 2))


class _Body(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    values: dict[str, int]


def _read(data: bytes, limit: int) -> _Body:
    from core.monitor.backend.json_body import read_json_body

    blocks = iter(((data[:2], True), (data[2:-1], True), (data[-1:], False)))

    async def receive() -> Message:
        block, more = next(blocks)
        return {"type": "http.request", "body": block, "more_body": more}

    request = Request({"type": "http"}, receive)
    return asyncio.run(
        read_json_body(request, _Body, max_bytes=limit, too_large="超限", invalid="格式错误")
    )


class TestJsonBody:
    def test_unique_objects_at_all_levels(self) -> None:
        from core.monitor.backend.json_body import parse_unique_json

        assert parse_unique_json('[{"a":1},{"a":2}]') == [{"a": 1}, {"a": 2}]
        for text in ('{"b":1,"b":2}', '[{"a":{"b":1,"b":2}}]'):
            with pytest.raises(ValueError):
                parse_unique_json(text)

    def test_stream_boundary_and_bom(self) -> None:
        data = '{"values":{"总数":2}}'.encode("utf-8-sig")
        assert _read(data, len(data)) == _Body(values={"总数": 2})
        with pytest.raises(HTTPException) as exc:
            _read(data, len(data) - 1)
        assert (exc.value.status_code, exc.value.detail) == (413, "超限")

    def test_rejects_invalid_input(self) -> None:
        for data in (b'{"values":{"a":1,"a":3}}', b'{"values":{"a":"1"}}', b"xxx", b"xx\xff"):
            with pytest.raises(HTTPException) as exc:
                _read(data, 100)
            assert (exc.value.status_code, exc.value.detail) == (422, "格式错误")

    @pytest.mark.parametrize("duplicate", [False, True])
    def test_original_preview(self, tmp_path: Path, duplicate: bool) -> None:
        app = FastAPI()
        app.include_router(create_quiz_router(tmp_path))
        text = (
            '[{"question":"标题","answer":"答案"' + (',"answer":"冲突"' if duplicate else "") + "}]"
        )
        with TestClient(app) as client:
            reply = client.post("/api/datasets/preview", json={"format": "json", "text": text})
        if duplicate:
            assert reply.status_code == 422
        else:
            assert reply.status_code == 200
            assert reply.json()["questions"][0]["answer"] == "答案"


@pytest.fixture
def history() -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE library(id INTEGER PRIMARY KEY, snapshot TEXT NOT NULL)")
        db.execute("INSERT INTO library VALUES(1, ?)", ('{"banks":[{"id":"keep"}]}',))
        db.execute("CREATE TABLE quiz_runs(seq INTEGER PRIMARY KEY, result TEXT NOT NULL)")
        yield db


def _insert(db: sqlite3.Connection, count: int, **changes: object) -> None:
    start = db.execute("SELECT coalesce(max(seq),0) FROM quiz_runs").fetchone()[0]
    db.executemany(
        "INSERT INTO quiz_runs(result) VALUES(?)",
        [
            (json.dumps(_record(id=f"r{i}", **changes)),)
            for i in range(start + 1, start + count + 1)
        ],
    )


class TestRetention:
    def test_comparison_id(self) -> None:
        assert Run.model_validate(_record()).comparison_id is None
        assert Run.model_validate(_record(comparison_id=None)).comparison_id is None
        assert Run.model_validate(_record(comparison_id="batch_1-x")).comparison_id == "batch_1-x"
        for invalid in ("", "bad/group", "a" * 65, False):
            with pytest.raises(ValidationError):
                Run.model_validate(_record(comparison_id=invalid))

    def test_independent_history_windows(self, history: sqlite3.Connection) -> None:
        _insert(history, 2, bank_id="keep")
        _insert(history, 11)
        _insert(history, 3, comparison_id=None)
        _insert(history, 26, bank_id="keep", comparison_id="batch")
        quiz_store._trim_runs(history)
        saved = [seq for (seq,) in history.execute("SELECT seq FROM quiz_runs ORDER BY seq")]
        assert saved == [2, *range(7, 17), *range(19, 43)]

    def test_read_limit_in_descending_order(self, history: sqlite3.Connection) -> None:
        _insert(history, 55)
        assert [run.id for run in quiz_store._runs(history)] == [f"r{i}" for i in range(55, 1, -1)]

    def test_ordinary_history_keeps_latest_active_bank(self, history: sqlite3.Connection) -> None:
        _insert(history, 2, bank_id="keep")
        _insert(history, 13)
        quiz_store._trim_runs(history)
        assert [run.id for run in quiz_store._runs(history)] == [
            f"r{i}" for i in range(15, 5, -1)
        ] + ["r2"]

    def test_empty_history(self, history: sqlite3.Connection) -> None:
        quiz_store._trim_runs(history)
        assert quiz_store._runs(history) == []


class TestJudgeGrade:
    _GRADE = {"id": "item_1", "score": 0.5, "reason": "部分命中", "evidence": "  保留原文\n"}

    def test_accepts_three_scores_and_preserves_evidence(self) -> None:
        from core.monitor.backend.quiz_models import JudgeGrade

        for score in (0, 0.5, 1):
            data = {**self._GRADE, "score": score}
            grade = JudgeGrade.model_validate_json(json.dumps(data))
            assert json.loads(grade.model_dump_json()) == data
        limit = {**self._GRADE, "reason": " 理" + "由" * 399 + " ", "evidence": "文" * 300}
        assert len(JudgeGrade.model_validate(limit).reason) == 400

    def test_rejects_wrong_types_and_invalid_scores(self) -> None:
        from core.monitor.backend.quiz_models import JudgeGrade

        for value in (False, True, -0.5, 0.25, 2, "0.5", None):
            with pytest.raises(ValidationError):
                JudgeGrade.model_validate({**self._GRADE, "score": value})

    def test_rejects_unusable_reason_and_evidence(self) -> None:
        from core.monitor.backend.quiz_models import JudgeGrade

        for field, value in (
            ("id", "a/b"),
            ("reason", "English only"),
            ("reason", "字" * 401),
            ("evidence", " \n\t"),
            ("evidence", "字" * 301),
            ("extra", "未声明字段"),
        ):
            with pytest.raises(ValidationError):
                JudgeGrade.model_validate({**self._GRADE, field: value})

    def test_ordinary_record_remains_readable(self) -> None:
        run = Run.model_validate_json(json.dumps(_record()))
        assert run.results[0].passed and run.results[0].score == 1

    def test_record_still_rejects_wrong_rule_score(self) -> None:
        answer = Run.model_validate(_record()).results[0].model_dump()
        with pytest.raises(ValidationError):
            Run.model_validate(_record(results=[{**answer, "score": 0, "passed": False}]))


class TestComparisonSize:
    def test_marker_constraints(self, tmp_path: Path) -> None:
        with quiz_store._store(tmp_path) as db:
            for key, size in ((2, 8), (1, 24), (1, 0)):
                with pytest.raises(sqlite3.IntegrityError):
                    db.execute(
                        "INSERT INTO comparison_remainder(id, comparison_id, size) "
                        "VALUES(?, 'a', ?)",
                        (key, size),
                    )

    @pytest.mark.parametrize("size", [8, 16])
    def test_matching_marker_ignores_newer_ordinary(self, tmp_path: Path, size: int) -> None:
        with quiz_store._store(tmp_path) as db:
            _insert(db, 1, comparison_id="old")
            for index in range(size):
                _insert(
                    db, 1, comparison_id="current", model=f"m{index // 8}", bank_id=f"b{index % 8}"
                )
            _insert(db, 1)
            db.execute(
                "INSERT INTO comparison_remainder(id, comparison_id, size) VALUES(1, 'current', ?)",
                (size,),
            )
        snapshot = quiz_store.read_runs(tmp_path)
        assert json.loads(snapshot.model_dump_json())["comparison_size"] == size
        assert snapshot.runs[0].comparison_id is None
        assert snapshot.runs[-1].comparison_id == "old"

    def test_unmarked_round_is_not_assumed_complete(self, tmp_path: Path) -> None:
        with quiz_store._store(tmp_path) as db:
            _insert(db, 8, comparison_id="batch")
        snapshot = quiz_store.read_runs(tmp_path)
        assert len(snapshot.runs) == 8
        assert "comparison_size" not in json.loads(snapshot.model_dump_json())

    def test_unrelated_marker_is_ignored(self, tmp_path: Path) -> None:
        with quiz_store._store(tmp_path) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS comparison_remainder("
                "id INTEGER PRIMARY KEY, comparison_id TEXT, size INTEGER)"
            )
            db.execute(
                "INSERT INTO comparison_remainder(id, comparison_id, size) VALUES(1, 'old', 8)"
            )
            _insert(db, 1)
        assert "comparison_size" not in quiz_store.read_runs(tmp_path).model_dump()
        with quiz_store._store(tmp_path) as db:
            _insert(db, 8, comparison_id="old")
            _insert(db, 1, comparison_id="new")
        assert "comparison_size" not in quiz_store.read_runs(tmp_path).model_dump()
