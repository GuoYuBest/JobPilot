"""本地评测库。只留统计快照和离线基准结果，不复制任务、事件或测试输出。"""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock

from pydantic import AwareDatetime, Field

from .evaluation import Measurements, RequestScore, measure
from .event_feed import iter_history

_LOCK = Lock()


class BenchmarkGroup(Measurements):
    name: str = Field(pattern=r"^[一-龥]{2,16}$")
    passed: int = Field(ge=0)
    total: int = Field(ge=1)


class BenchmarkRun(Measurements):
    suite: str = Field(pattern=r"^workflow-v[0-9]+$")
    build_id: str | None = Field(pattern=r"^[0-9a-f]{16}$")
    started: AwareDatetime
    elapsed_ms: float = Field(ge=0)
    groups: list[BenchmarkGroup]


class EvaluationReport(Measurements):
    refreshed: AwareDatetime
    skipped: int
    fragments: int
    retained: int
    requests: list[RequestScore]
    benchmarks: list[BenchmarkRun]


@contextmanager
def _store(directory: Path) -> Iterator[sqlite3.Connection]:
    if directory.resolve() != directory.absolute():
        raise OSError("评测库不允许重定向")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / "evaluation.sqlite3"
    for suffix in ("", "-journal", "-wal", "-shm"):
        target = path.with_name(path.name + suffix)
        if (
            target.is_symlink()
            or target.is_junction()
            or (target.exists() and (not target.is_file() or target.stat().st_nlink != 1))
        ):
            raise OSError("评测数据库需要独立文件")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("""CREATE TABLE IF NOT EXISTS measurements (
            request_id TEXT PRIMARY KEY, started TEXT NOT NULL, events INTEGER NOT NULL,
            summary TEXT NOT NULL
        ) STRICT""")
        db.execute("""CREATE TABLE IF NOT EXISTS benchmarks (
            started TEXT PRIMARY KEY, result TEXT NOT NULL
        ) STRICT""")
        yield db


def save_benchmark(directory: Path, result: BenchmarkRun) -> None:
    with _LOCK, _store(directory) as db:
        db.execute(
            "INSERT INTO benchmarks VALUES(?,?)",
            (result.started.isoformat(), result.model_dump_json()),
        )


def evaluate_history(directory: Path) -> EvaluationReport:
    """刷新时重算仍有起点的请求。过期归档不删除历史，短片段不能回退已有进度。"""
    with _LOCK:
        scores, skipped, fragments = measure(iter_history(directory))
        with _store(directory) as db:
            db.executemany(
                """INSERT INTO measurements VALUES(?,?,?,?)
                   ON CONFLICT(request_id) DO UPDATE
                   SET events=excluded.events, summary=excluded.summary
                   WHERE measurements.started=excluded.started
                     AND measurements.events<=excluded.events
                     AND measurements.summary<>excluded.summary""",
                [
                    (row.request_id, row.started.isoformat(), row.events, row.model_dump_json())
                    for row in scores
                ],
            )
            rows = [
                RequestScore.model_validate_json(data)
                for (data,) in db.execute(
                    "SELECT summary FROM measurements ORDER BY started DESC,request_id"
                )
            ]
            runs = [
                BenchmarkRun.model_validate_json(data)
                for (data,) in db.execute(
                    "SELECT result FROM benchmarks ORDER BY started DESC LIMIT 12"
                )
            ]
        return EvaluationReport(
            refreshed=datetime.now(UTC),
            skipped=skipped,
            fragments=fragments,
            retained=len(rows) - len(scores),
            requests=rows,
            benchmarks=runs,
        )
