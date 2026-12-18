"""中文题库的版本快照、单次运行及本机评测历史。"""

import logging
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from threading import Thread
from time import perf_counter
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .evaluation_store import get_evaluation_path, open_quiz_store
from .quiz_models import Comparison, Identifier, Library, Question, Run, initial_library

_logger = logging.getLogger("uvicorn.monitor")
COMPARISON_BANKS = 8
_FULL_COMPARISON = COMPARISON_BANKS * 3
_INTERRUPTED = "上次评测中断，未取得完整结果。请核实后重新运行。"
_FAILED = "评测失败，请检查本机 Ollama 服务、模型和题库后重新运行。"
_JUDGE_INTERRUPTED = "Codex 评分中断，已发送的请求状态待核实。未保存评分，不会自动重发。"
_JUDGE_FAILED = "Codex 评分失败或结果无法核实。未保存评分，不会自动重发，请核查后再操作。"

type _Progress = Callable[[int], None]
type _Evaluate = Callable[[_Progress], Run]


class QuizConflictError(Exception):
    """仅使用固定说明，不携带题目、模型输出或内部错误。"""


class ActiveRun(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    bank_id: Identifier
    done: int = Field(ge=0, le=200)
    total: int = Field(ge=1, le=200)
    judge_run_id: Identifier | None = Field(default=None, exclude_if=lambda value: value is None)


class RunHistory(BaseModel):
    active: ActiveRun | None
    error: str | None
    runs: list[Run]
    comparison_size: Literal[8, 16] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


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
        db.execute("""CREATE TABLE IF NOT EXISTS comparison_remainder (
            id INTEGER PRIMARY KEY CHECK(id=1), comparison_id TEXT NOT NULL,
            size INTEGER NOT NULL CHECK(size IN (8,16))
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
        if row[1] not in (_FAILED, _INTERRUPTED, _JUDGE_FAILED, _JUDGE_INTERRUPTED):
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
    cause = _JUDGE_INTERRUPTED if active.judge_run_id else _INTERRUPTED
    db.execute("UPDATE activity SET progress=NULL,error=? WHERE id=1", (cause,))
    return None, cause


def _check_available(directory: Path, db: sqlite3.Connection) -> None:
    if _activity(directory, db)[0] is not None:
        raise QuizConflictError("评测正在运行，请完成后再操作。")


def _check_revision(db: sqlite3.Connection, revision: int) -> Library:
    current = _library(db)
    if current.revision != revision:
        raise QuizConflictError("题库已更新，请刷新并核对内容。")
    return current


def save_library(directory: Path, library: Library) -> Library:
    with _store(directory) as db:
        _check_available(directory, db)
        _check_revision(db, library.revision)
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


def _comparison_size(db: sqlite3.Connection, runs: list[Run]) -> Literal[8, 16] | None:
    # 只有用户从已完成的最新轮次删除过模型，才允许按缩减后的规模展示成绩。
    marker = db.execute("SELECT comparison_id,size FROM comparison_remainder WHERE id=1").fetchone()
    if not marker or marker[0] != next(
        (run.comparison_id for run in runs if run.comparison_id), None
    ):
        return None
    size: Literal[8, 16] = marker[1]
    batch = [run for run in runs if run.comparison_id == marker[0]]
    if len(batch) != size or len({run.model for run in batch}) * COMPARISON_BANKS != size:
        raise ValueError("缩减后的对比记录与已保存规模不一致")
    return size


def read_runs(directory: Path) -> RunHistory:
    with _store(directory) as db:
        active, error = _activity(directory, db)
        runs = _runs(db)
        return RunHistory(
            active=active, error=error, runs=runs, comparison_size=_comparison_size(db, runs)
        )


def delete_comparison_model(
    directory: Path, comparison_id: str, model: str, run_ids: list[str], judged_run_ids: list[str]
) -> int:
    """核对已完成轮次，仅删除指定模型的八套答卷及附带评审。"""
    with _store(directory) as db:
        _check_available(directory, db)
        runs = [run for run in _runs(db) if run.comparison_id is not None]
        if not runs or runs[0].comparison_id != comparison_id:
            raise QuizConflictError("该轮对比已删除或已有新一轮对比，请刷新核对。")
        batch = [run for run in runs if run.comparison_id == comparison_id]
        expected = _comparison_size(db, runs) or _FULL_COMPARISON
        if (
            len(batch) != expected
            or len({run.id for run in batch}) != expected
            or len({run.bank_id for run in batch}) != COMPARISON_BANKS
            or len({run.model for run in batch}) != expected // COMPARISON_BANKS
            or len({(run.model, run.bank_id) for run in batch}) != expected
            or len({(run.revision, run.prompt_version, run.sdk_version) for run in batch}) != 1
        ):
            raise QuizConflictError("本轮对比未完成或记录不一致，请刷新核对。")
        current = [run for run in batch if run.model == model]
        if (
            len(current) != COMPARISON_BANKS
            or len(current) != len(run_ids)
            or {run.id for run in current} != set(run_ids)
            or {run.id for run in current if run.judge is not None} != set(judged_run_ids)
        ):
            raise QuizConflictError("对比记录或评审已变化，请刷新核对后再删除。")
        deleted = db.execute(
            "DELETE FROM quiz_runs WHERE json_extract(result,'$.comparison_id')=? "
            "AND json_extract(result,'$.model')=?",
            (comparison_id, model),
        ).rowcount
        if deleted != len(current):
            raise ValueError("对比记录数量异常")
        if expected > deleted:
            db.execute(
                "INSERT OR REPLACE INTO comparison_remainder VALUES(1,?,?)",
                (comparison_id, expected - deleted),
            )
        else:
            db.execute("DELETE FROM comparison_remainder")
        return deleted


def _attach_judge(db: sqlite3.Connection, run: Run) -> None:
    """只在原始快照未变且没有评分时附加裁判结果，不改变序号和原有字段。"""
    current = db.execute(
        "SELECT seq,result FROM quiz_runs WHERE json_extract(result,'$.id')=?", (run.id,)
    ).fetchall()
    if (
        run.judge is None
        or len(current) != 1
        or Run.model_validate_json(current[0][1]) != run.model_copy(update={"judge": None})
    ):
        raise ValueError("原评测快照已变化")
    db.execute(
        "UPDATE quiz_runs SET result=json_set(result,'$.judge',json(?)) WHERE seq=?",
        (run.judge.model_dump_json(), current[0][0]),
    )


def _execute(
    directory: Path, lease: sqlite3.Connection, active: ActiveRun, evaluate: _Evaluate
) -> None:
    started = perf_counter()
    operation = "Codex 评分" if active.judge_run_id else "题库评测"

    def progress(done: int) -> None:
        if type(done) is not int or not active.done < done <= active.total:
            raise ValueError("评测进度异常")
        active.done = done
        with _store(directory) as db:
            db.execute("UPDATE activity SET progress=? WHERE id=1", (active.model_dump_json(),))

    with closing(lease):
        try:
            run = evaluate(progress)
            if active.done != active.total:
                raise ValueError("评测进度不完整")
            with _store(directory) as db:
                if active.judge_run_id:
                    if run.id != active.judge_run_id or run.bank_id != active.bank_id:
                        raise ValueError("裁判结果与所选记录不一致")
                    _attach_judge(db, run)
                else:
                    db.execute("INSERT INTO quiz_runs(result) VALUES(?)", (run.model_dump_json(),))
                    if run.comparison_id:
                        db.execute("DELETE FROM comparison_remainder")
                    _trim_runs(db)
                db.execute("DELETE FROM activity WHERE id=1")
        except Exception as error:
            _logger.error(
                "%s失败 | type=%s | elapsed_ms=%.2f",
                operation,
                type(error).__name__,
                (perf_counter() - started) * 1000,
            )
            try:
                with _store(directory) as db:
                    cause = _JUDGE_FAILED if active.judge_run_id else _FAILED
                    db.execute("UPDATE activity SET progress=NULL,error=? WHERE id=1", (cause,))
            except (OSError, sqlite3.Error, RuntimeError) as failure:
                _logger.error("评测状态写入失败 | type=%s", type(failure).__name__)
            return
    _logger.info("%s完成 | elapsed_ms=%.2f", operation, (perf_counter() - started) * 1000)


def _launch(
    directory: Path,
    prepare: Callable[[sqlite3.Connection, list[Run]], tuple[ActiveRun, _Evaluate]],
) -> RunHistory:
    """提交启动记录后再启动唯一工作线程。请求结束、界面切换均不重启任务。"""
    with ExitStack() as cleanup:
        with _store(directory) as db:
            _check_available(directory, db)
            runs = _runs(db)
            active, evaluate = prepare(db, runs)
            lease = _claim_worker(directory)
            if lease is None:
                raise QuizConflictError("评测正在运行，请完成后再操作。")
            cleanup.callback(lease.close)
            db.execute(
                "INSERT OR REPLACE INTO activity VALUES(1,?,NULL)", (active.model_dump_json(),)
            )
            history = RunHistory(
                active=active.model_copy(),
                error=None,
                runs=runs,
                comparison_size=_comparison_size(db, runs),
            )
        Thread(
            target=_execute,
            args=(directory, lease, active, evaluate),
            daemon=True,
            name="jobpilot-quiz",
        ).start()
        cleanup.pop_all()
        return history


def start_run(
    directory: Path, bank_id: str, revision: int, *, comparison: Comparison | None = None
) -> RunHistory:
    def prepare(db: sqlite3.Connection, _: list[Run]) -> tuple[ActiveRun, _Evaluate]:
        library = _check_revision(db, revision)
        bank = next((item for item in library.banks if item.id == bank_id), None)
        if not bank or not bank.questions:
            raise QuizConflictError("所选题库不存在或没有题目，请检查题库。")

        def evaluate(progress: _Progress) -> Run:
            from workbench.evaluation.quiz_eval import evaluate_dataset

            run = (
                evaluate_dataset(bank, revision, progress, comparison=comparison)
                if comparison
                else evaluate_dataset(bank, revision, progress)
            )
            if (
                run.judge is not None
                or run.comparison_id != (comparison.id if comparison else None)
                or (comparison is not None and run.model != comparison.model)
                or run.revision != revision
                or run.bank_id != bank.id
                or run.bank_name != bank.name
                or [item.model_dump(include=set(Question.model_fields)) for item in run.results]
                != [item.model_dump() for item in bank.questions]
            ):
                raise ValueError("评测记录与题库不一致")
            return run

        return ActiveRun(bank_id=bank.id, done=0, total=len(bank.questions)), evaluate

    return _launch(directory, prepare)


def start_judge(directory: Path, run_id: str) -> RunHistory:
    """只评测已完成快照中的开放题，不重新作答或读取当前题库。"""

    def prepare(_: sqlite3.Connection, runs: list[Run]) -> tuple[ActiveRun, _Evaluate]:
        matches = [run for run in runs if run.id == run_id]
        if len(matches) != 1:
            raise QuizConflictError("无法唯一定位所选评测记录，请刷新核对。")
        original = matches[0].model_copy(deep=True)
        if original.judge is not None:
            raise QuizConflictError("本次记录已有 Codex 评分，请刷新查看。")
        total = sum(bool(row.keywords) for row in original.results)
        if not total:
            raise QuizConflictError("本次记录没有开放题，无需调用 Codex。")

        def evaluate(progress: _Progress) -> Run:
            from workbench.evaluation.judge_eval import evaluate_judge

            report = evaluate_judge(original, progress)
            return Run.model_validate({**original.model_dump(), "judge": report.model_dump()})

        active = ActiveRun(bank_id=original.bank_id, done=0, total=total, judge_run_id=run_id)
        return active, evaluate

    return _launch(directory, prepare)
