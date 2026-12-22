"""本地评测库。只留统计快照和离线基准结果，不复制任务、事件或测试输出。"""

import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import Literal, Self

from pydantic import AwareDatetime, Field, StrictBool, model_validator

from workbench.monitor.backend.event_feed import iter_history
from workbench.monitor.backend.monitor_events import MonitorEvent
from workbench.workflow.delivery import delivery_gap
from workbench.workflow.delivery_monitor import DeliveryMonitor
from workbench.workflow.task_store import (
    TASK_ID_PATTERN,
    get_development_task,
    open_task_store,
)

from .evaluation import DeliveryEvidence, Measurements, RequestScore, measure

_LOCK = Lock()


class BenchmarkGroup(Measurements):
    name: str = Field(pattern=r"^[一-龥]{2,16}$")
    passed: int = Field(ge=0)
    total: int = Field(ge=1)


class RunInfo(Measurements):
    suite: str = Field(pattern=r"^workflow-v[0-9]+$")
    build_id: str | None = Field(pattern=r"^[0-9a-f]{16}$")
    started: AwareDatetime
    elapsed_ms: float = Field(ge=0)


class BenchmarkRun(RunInfo):
    groups: list[BenchmarkGroup]


type Branch = list[Literal["routed", "clarify", "unavailable", "error", "unknown"]]


class WorkflowSample(Measurements):
    group: str = Field(pattern=r"^[一-龥]{2,16}$")
    name: str = Field(pattern=r"^[一-龥]{2,32}$")
    expected: list[Branch] = Field(min_length=1)
    observed: list[Branch]
    assertions: StrictBool


class CaseScore(WorkflowSample):
    matched: StrictBool

    @model_validator(mode="after")
    def check_evidence(self) -> Self:
        if not all(self.expected) or self.matched != (self.observed == self.expected):
            raise ValueError("场景得分与状态记录不符")
        return self


class LangSmithRun(RunInfo):
    sdk_version: str = Field(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+$")
    cases: list[CaseScore] = Field(min_length=1)

    @model_validator(mode="after")
    def check_cases(self) -> Self:
        if len({case.name for case in self.cases}) != len(self.cases):
            raise ValueError("场景重复")
        return self


class EvaluationReport(Measurements):
    refreshed: AwareDatetime
    skipped: int
    fragments: int
    retained: int
    requests: list[RequestScore]
    benchmarks: list[BenchmarkRun]
    langsmith_runs: list[LangSmithRun]


def get_evaluation_path(
    directory: Path,
    filename: Literal[
        "evaluation.sqlite3", "quiz.sqlite3", "quiz-worker.sqlite3", "issues.sqlite3"
    ],
) -> Path:
    """只使用宿主指定的评测目录，数据库及 SQLite 边文件均不可重定向。"""
    if directory.resolve() != directory.absolute():
        raise OSError("评测库不允许重定向")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / filename
    for suffix in ("", "-journal", "-wal", "-shm"):
        target = path.with_name(path.name + suffix)
        if (
            target.is_symlink()
            or target.is_junction()
            or (target.exists() and (not target.is_file() or target.stat().st_nlink != 1))
        ):
            raise OSError("评测数据库需要独立文件")
    return path


@contextmanager
def open_quiz_store(directory: Path) -> Iterator[sqlite3.Connection]:
    """题库含用户输入及模型回答，与仅保存统计的评测库分开。"""
    with _LOCK, closing(sqlite3.connect(get_evaluation_path(directory, "quiz.sqlite3"))) as db, db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN IMMEDIATE")
        yield db


@contextmanager
def _store(directory: Path) -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(get_evaluation_path(directory, "evaluation.sqlite3"))) as db, db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("""CREATE TABLE IF NOT EXISTS measurements (
            request_id TEXT PRIMARY KEY, started TEXT NOT NULL, events INTEGER NOT NULL,
            summary TEXT NOT NULL
        ) STRICT""")
        db.execute("""CREATE TABLE IF NOT EXISTS benchmarks (
            started TEXT PRIMARY KEY, result TEXT NOT NULL
        ) STRICT""")
        db.execute("""CREATE TABLE IF NOT EXISTS langsmith_runs (
            started TEXT PRIMARY KEY, result TEXT NOT NULL
        ) STRICT""")
        yield db


def save_benchmark(directory: Path, result: BenchmarkRun) -> None:
    with _LOCK, _store(directory) as db:
        db.execute(
            "INSERT INTO benchmarks VALUES(?,?)",
            (result.started.isoformat(), result.model_dump_json()),
        )


def save_langsmith_run(directory: Path, result: LangSmithRun) -> None:
    with _LOCK, _store(directory) as db:
        db.execute(
            "INSERT INTO langsmith_runs VALUES(?,?)",
            (result.started.isoformat(), result.model_dump_json()),
        )


def _delivery_history(
    directory: Path, monitors: dict[str, DeliveryMonitor]
) -> Iterator[MonitorEvent | None]:
    for event in iter_history(directory):
        if event is not None and event.request_id != "-":
            monitor = monitors.get(event.request_id)
            if monitor is None:
                monitor = monitors[event.request_id] = DeliveryMonitor()
            monitor.add(event)
        yield event


def _attach_delivery(rows: list[RequestScore], monitors: dict[str, DeliveryMonitor]) -> None:
    """仅关联本项目原任务，评测库不复制回执或保存可能过期的交付结论。"""
    candidates = [r for r in rows if r.intent == "execution" and r.developer]
    if not candidates:
        return
    for row in candidates:
        row.delivery = DeliveryEvidence(status="unavailable")
    try:
        with open_task_store():
            for row in candidates:
                if re.fullmatch(TASK_ID_PATTERN, row.request_id) is None:
                    row.delivery = DeliveryEvidence(status="missing")
                    continue
                try:
                    task = get_development_task(row.request_id)
                except ValueError:
                    continue
                if not task or task.is_evaluation:
                    row.delivery = DeliveryEvidence(status="missing")
                    continue
                if receipt := task.delivery:
                    row.delivery = DeliveryEvidence(
                        status="confirmed",
                        revision=task.revision,
                        commit_id=receipt.commit_id,
                        confirmed_at=receipt.confirmed_at,
                    )
                else:
                    gap = delivery_gap(task.state)
                    monitor = monitors.get(task.request_id)
                    row.delivery = DeliveryEvidence(
                        status=gap
                        or ("pending" if monitor and monitor.matches(task.state) else "log"),
                        revision=task.revision,
                    )
    except (OSError, sqlite3.Error):
        # 任务库故障不应抹去可读取的历史，受影响的请求保持不可核实。
        return


def evaluate_history(directory: Path, *, include_tasks: bool = False) -> EvaluationReport:
    """刷新时重算仍有起点的请求。过期归档不删除历史，短片段不能回退已有进度。"""
    with _LOCK:
        monitors: dict[str, DeliveryMonitor] = {}
        events = (
            _delivery_history(directory, monitors) if include_tasks else iter_history(directory)
        )
        scores, skipped, fragments = measure(events)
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
            experiments = [
                LangSmithRun.model_validate_json(data)
                for (data,) in db.execute(
                    "SELECT result FROM langsmith_runs ORDER BY started DESC LIMIT 12"
                )
            ]
        if include_tasks:
            _attach_delivery(rows, monitors)
        return EvaluationReport(
            refreshed=datetime.now(UTC),
            skipped=skipped,
            fragments=fragments,
            retained=len(rows) - len(scores),
            requests=rows,
            benchmarks=runs,
            langsmith_runs=experiments,
        )
