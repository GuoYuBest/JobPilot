"""中文题库的版本快照、单次运行及本机评测历史。"""

import logging
import sqlite3
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from threading import Thread
from time import perf_counter

from pydantic import BaseModel, ConfigDict, Field

from .evaluation_store import get_evaluation_path, open_quiz_store
from .quiz_models import Comparison, Dataset, Identifier, Library, Question, Run, initial_library

_logger = logging.getLogger("uvicorn.monitor")
_INTERRUPTED = "上次评测中断，未取得完整结果。请核实后重新运行。"
_FAILED = "评测失败，请检查本机 Ollama 服务、模型和题库后重新运行。"


class QuizConflictError(Exception):
    """仅使用固定说明，不携带题目、模型输出或内部错误。"""


class ActiveRun(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    bank_id: Identifier
    done: int = Field(ge=0, le=200)
    total: int = Field(ge=1, le=200)


class RunHistory(BaseModel):
    active: ActiveRun | None
    error: str | None
    runs: list[Run]


@contextmanager
def _store(directory: Path) -> Iterator[sqlite3.Connection]:
    with open_quiz_store(directory) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS library (
            id INTEGER PRIMARY KEY CHECK(id=1), snapshot TEXT NOT NULL
        ) STRICT""")
        db.execute("""CREATE TABLE IF NOT EXISTS activity (
            id INTEGER PRIMARY KEY CHECK(id=1), progress TEXT, error TEXT
        ) STRICT""")
        db.execute("""CREATE TABLE IF NOT EXISTS quiz_runs (
            seq INTEGER PRIMARY KEY, result TEXT NOT NULL
        ) STRICT""")
        yield db


def _library(db: sqlite3.Connection) -> Library:
    row = db.execute("SELECT snapshot FROM library WHERE id=1").fetchone()
    if row is not None:
        return Library.model_validate_json(row[0])
    library = initial_library()
    db.execute("INSERT INTO library VALUES(1,?)", (library.model_dump_json(),))
    return library


def read_library(directory: Path) -> Library:
    with _store(directory) as db:
        return _library(db)


def _claim_worker(directory: Path) -> sqlite3.Connection | None:
    """独立 SQLite 写锁随进程退出释放，模型运行期间不占用数据事务。"""
    path = get_evaluation_path(directory, "quiz-worker.sqlite3")
    db = sqlite3.connect(path, timeout=0, check_same_thread=False)
    try:
        db.execute("BEGIN IMMEDIATE")
    except sqlite3.Error as error:
        db.close()
        if error.sqlite_errorcode == sqlite3.SQLITE_BUSY:
            return None
        raise
    return db


def _activity(directory: Path, db: sqlite3.Connection) -> tuple[ActiveRun | None, str | None]:
    row = db.execute("SELECT progress,error FROM activity WHERE id=1").fetchone()
    if row is None:
        return None, None
    if row[0] is None:
        if row[1] not in (_FAILED, _INTERRUPTED):
            raise ValueError("评测状态无效")
        return None, row[1]
    active = ActiveRun.model_validate_json(row[0])
    if active.done > active.total or row[1] is not None:
        raise ValueError("评测进度无效")
    # 数据事务串行化读取与启动。能再次取得写锁意味着原进程已退出，不自动重跑。
    lease = _claim_worker(directory)
    if lease is None:
        return active, None
    lease.close()
    db.execute("UPDATE activity SET progress=NULL,error=? WHERE id=1", (_INTERRUPTED,))
    return None, _INTERRUPTED


def _check_revision(directory: Path, db: sqlite3.Connection, revision: int) -> Library:
    if _activity(directory, db)[0] is not None:
        raise QuizConflictError("评测正在运行，请完成后再操作。")
    current = _library(db)
    if current.revision != revision:
        raise QuizConflictError("题库已更新，请刷新并核对内容。")
    return current


def save_library(directory: Path, library: Library) -> Library:
    with _store(directory) as db:
        _check_revision(directory, db, library.revision)
        updated = Library(revision=library.revision + 1, banks=library.banks)
        db.execute("UPDATE library SET snapshot=? WHERE id=1", (updated.model_dump_json(),))
        return updated


def _runs(db: sqlite3.Connection) -> list[Run]:
    return [
        Run.model_validate_json(data)
        for (data,) in db.execute("SELECT result FROM quiz_runs ORDER BY seq DESC LIMIT 54")
    ]


def _trim_runs(db: sqlite3.Connection) -> None:
    # 轮流评测多个任务集时，复测一个题库不应挤掉其他题库的最后一份基线。
    # 普通记录保留最近 10 次及各在用题库的最近一次。三模型对比单独保留 3 × 8 份。
    db.execute("""
        WITH ordinary AS (
            SELECT seq, json_extract(result, '$.bank_id') AS bank_id
            FROM quiz_runs WHERE json_extract(result, '$.comparison_id') IS NULL
        )
        DELETE FROM quiz_runs WHERE seq NOT IN (
            SELECT seq FROM (SELECT seq FROM ordinary ORDER BY seq DESC LIMIT 10)
            UNION
            SELECT max(seq) FROM ordinary
            WHERE bank_id IN (
                SELECT json_extract(item.value, '$.id')
                FROM library, json_each(library.snapshot, '$.banks') AS item
            )
            GROUP BY bank_id
            UNION
            SELECT seq FROM (
                SELECT seq FROM quiz_runs WHERE json_extract(result, '$.comparison_id') IS NOT NULL
                ORDER BY seq DESC LIMIT 24
            )
        )
    """)


def read_runs(directory: Path) -> RunHistory:
    with _store(directory) as db:
        active, error = _activity(directory, db)
        return RunHistory(active=active, error=error, runs=_runs(db))


def _execute(
    directory: Path,
    lease: sqlite3.Connection,
    bank: Dataset,
    revision: int,
    active: ActiveRun,
    comparison: Comparison | None,
) -> None:
    started = perf_counter()

    def progress(done: int) -> None:
        if not active.done < done <= active.total:
            raise ValueError("评测进度异常")
        active.done = done
        with _store(directory) as db:
            db.execute("UPDATE activity SET progress=? WHERE id=1", (active.model_dump_json(),))

    with closing(lease):
        try:
            from ..quiz_eval import evaluate_dataset

            run = (
                evaluate_dataset(bank, revision, progress, comparison=comparison)
                if comparison
                else evaluate_dataset(bank, revision, progress)
            )
            if (
                active.done != active.total
                or run.comparison_id != (comparison.id if comparison else None)
                or (comparison is not None and run.model != comparison.model)
                or run.revision != revision
                or run.bank_id != bank.id
                or run.bank_name != bank.name
                or [item.model_dump(include=set(Question.model_fields)) for item in run.results]
                != [item.model_dump() for item in bank.questions]
            ):
                raise ValueError("评测记录与题库不一致")
            with _store(directory) as db:
                db.execute("INSERT INTO quiz_runs(result) VALUES(?)", (run.model_dump_json(),))
                _trim_runs(db)
                db.execute("DELETE FROM activity WHERE id=1")
        except Exception as error:
            _logger.error(
                "题库评测失败 | type=%s | elapsed_ms=%.2f",
                type(error).__name__,
                (perf_counter() - started) * 1000,
            )
            try:
                with _store(directory) as db:
                    db.execute("UPDATE activity SET progress=NULL,error=? WHERE id=1", (_FAILED,))
            except (OSError, sqlite3.Error, RuntimeError) as failure:
                _logger.error("评测状态写入失败 | type=%s", type(failure).__name__)
            return
    _logger.info("题库评测完成 | elapsed_ms=%.2f", (perf_counter() - started) * 1000)


def start_run(
    directory: Path, bank_id: str, revision: int, *, comparison: Comparison | None = None
) -> RunHistory:
    """提交启动记录后再启动唯一工作线程。请求结束、界面切换均不重启任务。"""
    with ExitStack() as cleanup:
        with _store(directory) as db:
            library = _check_revision(directory, db, revision)
            bank = next((item for item in library.banks if item.id == bank_id), None)
            if not bank or not bank.questions:
                raise QuizConflictError("所选题库不存在或没有题目，请检查题库。")
            lease = _claim_worker(directory)
            if lease is None:
                raise QuizConflictError("评测正在运行，请完成后再操作。")
            cleanup.callback(lease.close)
            active = ActiveRun(bank_id=bank.id, done=0, total=len(bank.questions))
            db.execute(
                "INSERT OR REPLACE INTO activity VALUES(1,?,NULL)", (active.model_dump_json(),)
            )
            history = RunHistory(active=active.model_copy(), error=None, runs=_runs(db))
        Thread(
            target=_execute,
            args=(directory, lease, bank, revision, active, comparison),
            daemon=True,
            name="jobpilot-quiz",
        ).start()
        cleanup.pop_all()
        return history
