"""本机工作区的独立样本库。只接收采集边界已筛选并序列化的 JSON。"""

import hashlib
import json
import os
import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from time import time

from .candidate_records import SourceRun

_lock = Lock()
_connection: sqlite3.Connection | None = None
_users: set["SampleStore"] = set()


def _get_sample_path() -> Path:
    root = os.path.normcase(str(Path(__file__).resolve().parents[2]))
    workspace = hashlib.sha256(root.encode()).hexdigest()
    return Path.home() / ".jobpilot" / "capture" / f"{workspace}.sqlite3"


def _checked_path(*, create: bool) -> Path:
    path = _get_sample_path()
    if path.parent.resolve() != path.parent.absolute():
        raise OSError("样本目录不允许重定向")
    if create:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    for suffix in ("", "-journal", "-wal", "-shm"):
        target = path.with_name(path.name + suffix)
        if (
            target.is_symlink()
            or target.is_junction()
            or (target.exists() and (not target.is_file() or target.stat().st_nlink != 1))
        ):
            raise OSError("样本库需要独立文件")
    return path


def _connect() -> sqlite3.Connection:
    path = _checked_path(create=True)
    db = sqlite3.connect(path, timeout=0.05, check_same_thread=False)
    try:
        db.execute("PRAGMA trusted_schema = OFF")
        db.execute("PRAGMA secure_delete = ON")
        db.execute("PRAGMA foreign_keys = ON")
        if db.execute("PRAGMA foreign_keys").fetchone() != (1,):
            raise sqlite3.DatabaseError("样本库需要外键支持")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS runs (
                run TEXT PRIMARY KEY, alias TEXT NOT NULL, resume INTEGER NOT NULL,
                metadata TEXT NOT NULL, started_at REAL NOT NULL, updated_at REAL NOT NULL,
                outcome TEXT
            ) STRICT;
            CREATE INDEX IF NOT EXISTS by_alias ON runs(alias, updated_at);
            CREATE TABLE IF NOT EXISTS records (
                id INTEGER PRIMARY KEY, run TEXT NOT NULL REFERENCES runs(run) ON DELETE CASCADE,
                record TEXT NOT NULL
            ) STRICT;
            CREATE INDEX IF NOT EXISTS by_run ON records(run);
            CREATE TABLE IF NOT EXISTS case_files (
                run TEXT PRIMARY KEY REFERENCES runs(run) ON DELETE CASCADE,
                archive TEXT, review TEXT
            ) STRICT;
        """)
        return db
    except BaseException:
        db.close()
        raise


@contextmanager
def open_samples() -> Iterator["SampleStore"]:
    """每个上下文独立持有活动批次。最后一个使用者退出时关闭共享连接。"""
    global _connection
    store = SampleStore()
    with _lock:
        if _connection is None:
            _connection = _connect()
        _users.add(store)
    try:
        yield store
    finally:
        with _lock:
            _users.remove(store)
            if not _users and _connection is not None:
                db, _connection = _connection, None
                db.close()


def _check_id(value: str) -> None:
    if not re.fullmatch(r"[0-9a-f]{32}", value):
        raise ValueError("样本编号无效")


def _cutoff(retention_days: int) -> float:
    if type(retention_days) is not int or not 1 <= retention_days <= 365:
        raise ValueError("样本保留天数无效")
    return time() - retention_days * 86400


@dataclass(frozen=True, repr=False)
class ReviewSource:
    runs: list[SourceRun]
    history: dict[str, list[tuple[str, str]]]
    started_at: float
    archive: str | None
    case_review: str | None


def _has_reviews(db: sqlite3.Connection) -> bool:
    return (
        db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reviews'").fetchone()
        is not None
    )


def _load_source(db: sqlite3.Connection, alias: str) -> ReviewSource:
    runs = []
    history: dict[str, list[tuple[str, str]]] = {}
    has_reviews = _has_reviews(db)
    for run, resume, metadata, outcome in db.execute(
        "SELECT run, resume, metadata, outcome FROM runs WHERE alias=? ORDER BY started_at, rowid",
        (alias,),
    ):
        _check_id(run)
        if resume not in (0, 1):
            raise ValueError("恢复标志无效")
        records = db.execute("SELECT record FROM records WHERE run=? ORDER BY id", (run,))
        runs.append(
            SourceRun(run, alias, bool(resume), metadata, outcome, tuple(r[0] for r in records))
        )
        if has_reviews:
            for decision, source, action in db.execute(
                "SELECT decision, source, action FROM reviews WHERE run=? ORDER BY id", (run,)
            ):
                history.setdefault(f"{run}.{decision}", []).append((source, action))
    started = db.execute("SELECT started_at FROM runs WHERE run=?", (runs[0].run,)).fetchone()[0]
    archive = review = None
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='case_files'"
    ).fetchone():
        saved = db.execute(
            "SELECT archive,review FROM case_files WHERE run=?", (runs[0].run,)
        ).fetchone()
        if saved is not None:
            archive, review = saved
    return ReviewSource(runs, history, started, archive, review)


@contextmanager
def _reader(path: Path) -> Iterator[sqlite3.Connection]:
    """沿用活动连接。没有活动连接时只读打开，不初始化、迁移或清理。"""
    with _lock:
        source = (
            nullcontext(_connection)
            if _connection is not None
            else closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2))
        )
        with source as db, db:
            if _connection is None:
                db.execute("PRAGMA trusted_schema = OFF")
            db.execute("BEGIN")
            yield db


def observation_sources(
    days: int,
    *,
    request_alias: str | None = None,
    run: str | None = None,
    reviewed_only: bool = False,
) -> Iterator[ReviewSource | None]:
    """按请求读取已收尾快照，损坏编号占一个缺口。解析及聚合在事务外进行。"""
    if run is not None:
        _check_id(run)
        if request_alias is not None:
            raise ValueError("只接受一种来源编号")
    if request_alias is not None:
        _check_id(request_alias)
    path = _checked_path(create=False)
    if not path.exists():
        return
    with _reader(path) as db:
        if reviewed_only and not _has_reviews(db):
            return
        if run is not None:
            row = db.execute("SELECT alias FROM runs WHERE run=?", (run,)).fetchone()
            if row is None:
                return
            (request_alias,) = row
        aliases = db.execute(
            "SELECT alias FROM runs WHERE TRUE "
            + ("AND alias=? " if request_alias is not None else "")
            + (
                "AND alias IN (SELECT runs.alias FROM reviews JOIN runs USING(run)) "
                if reviewed_only
                else ""
            )
            + "GROUP BY alias "
            "HAVING MAX(updated_at)>? AND COUNT(outcome)=COUNT(*)",
            (*((request_alias,) if request_alias is not None else ()), _cutoff(days)),
        ).fetchall()
    for (alias,) in aliases:
        try:
            _check_id(alias)
            with _reader(path) as db:
                if not SampleStore._current(db, alias, days):
                    continue
                snapshot = _load_source(db, alias)
        except (ValueError, TypeError):
            yield None
            continue
        if not reviewed_only or snapshot.history:
            yield snapshot


class SampleStore:
    def __init__(self) -> None:
        self._active: dict[str, str] = {}

    @contextmanager
    def _transaction(self, *, write: bool = True) -> Iterator[sqlite3.Connection]:
        # 调用方持锁到提交后再更新活动批次，避免回滚时两者不一致。
        if self not in _users or _connection is None:
            raise RuntimeError("样本库未打开")
        with _connection as db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    @staticmethod
    def _prune(db: sqlite3.Connection, retention_days: int) -> int:
        active = {alias for user in _users for alias in user._active.values()}
        expired = db.execute(
            "SELECT alias FROM runs GROUP BY alias HAVING MAX(updated_at) <= ?",
            (_cutoff(retention_days),),
        )
        targets = [(alias,) for (alias,) in expired if alias not in active]
        db.executemany("DELETE FROM runs WHERE alias = ?", targets)
        return len(targets)

    def begin(
        self, alias: str, run: str, *, resume: bool, retention_days: int, metadata: str
    ) -> bool:
        """新请求不能重复创建。恢复只可附加到仍保留的原请求。"""
        _check_id(alias)
        _check_id(run)
        with _lock:
            with self._transaction() as db:
                first_run = "SELECT 1 FROM runs WHERE alias = ? AND resume = 0"
                # 无关的历史任务不触发清理。已登记的请求须在清理后再次确认未到期。
                if resume and not db.execute(first_run, (alias,)).fetchone():
                    return False
                self._prune(db, retention_days)
                original = db.execute(first_run, (alias,)).fetchone()
                if bool(original) != resume:
                    return False
                now = time()
                result = db.execute(
                    "INSERT INTO runs(run, alias, resume, metadata, started_at, updated_at) "
                    "VALUES(?, ?, ?, ?, ?, ?) ON CONFLICT(run) DO NOTHING",
                    (run, alias, resume, metadata, now, now),
                )
                if not result.rowcount:
                    return False
            self._active[run] = alias
            return True

    def append(self, run: str, record: str) -> None:
        with _lock, self._transaction() as db:
            changed = db.execute(
                "UPDATE runs SET updated_at = ? WHERE run = ? AND alias = ? AND outcome IS NULL",
                (time(), run, self._active.get(run)),
            )
            if not changed.rowcount:
                raise LookupError("未找到活动采集批次")
            db.execute("INSERT INTO records(run, record) VALUES(?, ?)", (run, record))

    def finish(self, run: str, outcome: str) -> None:
        with _lock:
            with self._transaction() as db:
                changed = db.execute(
                    "UPDATE runs SET updated_at = ?, outcome = ? "
                    "WHERE run = ? AND alias = ? AND outcome IS NULL",
                    (time(), outcome, run, self._active.get(run)),
                )
                if not changed.rowcount:
                    raise LookupError("未找到活动采集批次")
            del self._active[run]

    def delete(self, alias: str) -> int:
        """按请求删除全部批次和记录，包括仍在采集的批次。返回删除的请求数。"""
        _check_id(alias)
        with _lock:
            with self._transaction() as db:
                count = db.execute("DELETE FROM runs WHERE alias = ?", (alias,)).rowcount
            for user in _users:
                for run, owner in list(user._active.items()):
                    if owner == alias:
                        del user._active[run]
            return int(count > 0)

    def prune(self, retention_days: int) -> int:
        """手动清理到期的非活动请求，返回删除的请求数。"""
        with _lock, self._transaction() as db:
            return self._prune(db, retention_days)

    def review_sources(
        self, retention_days: int, run: str | None = None, *, reviewed_only: bool = False
    ) -> Iterator[ReviewSource]:
        """按请求取一致快照。解析、审核和输出在锁外完成。"""
        with _lock, self._transaction(write=False) as db:
            if reviewed_only and not _has_reviews(db):
                return
            if run is not None:
                _check_id(run)
                aliases = db.execute("SELECT alias FROM runs WHERE run=?", (run,)).fetchall()
            elif reviewed_only:
                aliases = db.execute(
                    "SELECT DISTINCT alias FROM reviews JOIN runs USING(run)"
                ).fetchall()
            else:
                aliases = db.execute("SELECT DISTINCT alias FROM runs").fetchall()
        for (alias,) in aliases:
            with _lock, self._transaction(write=False) as db:
                _check_id(alias)
                if not self._current(db, alias, retention_days):
                    continue
                snapshot = _load_source(db, alias)
            if not reviewed_only or snapshot.history:
                yield snapshot

    @staticmethod
    def _current(db: sqlite3.Connection, alias: str, retention_days: int) -> bool:
        return bool(
            db.execute(
                "SELECT 1 FROM runs WHERE alias=? GROUP BY alias "
                "HAVING MAX(updated_at)>? AND COUNT(outcome)=COUNT(*)",
                (alias, _cutoff(retention_days)),
            ).fetchone()
        )

    def complete_desktop(
        self,
        snapshot: ReviewSource,
        evidence: dict[str, object],
        retention_days: int,
        *,
        errors: list[dict[str, object]] | None = None,
    ) -> None:
        """只允许未过期的同一份待补快照收尾一次，不重置采集时间。"""
        from .desktop_source import _PENDING

        (batch,) = snapshot.runs
        if batch.outcome != _PENDING or snapshot.history:
            raise ValueError("旁路批次不在待补状态")
        outcome = json.dumps(
            {
                "status": "desktop_completed",
                "label": "unverified",
                "desktop": evidence,
                **({"errors": errors} if errors else {}),
            }
        )
        with _lock, self._transaction() as db:
            if (
                not self._current(db, batch.alias, retention_days)
                or _load_source(db, batch.alias) != snapshot
            ):
                raise ValueError("旁路批次已变化")
            db.execute("UPDATE runs SET outcome=? WHERE run=?", (outcome, batch.run))

    def save_case(
        self,
        snapshot: ReviewSource,
        retention_days: int,
        *,
        archive: str | None,
        review: str | None,
    ) -> None:
        """按首批次关联。收尾、样本核验与案例复核共享同一份快照检查。"""
        first = snapshot.runs[0]
        with _lock, self._transaction() as db:
            if (
                not self._current(db, first.alias, retention_days)
                or _load_source(db, first.alias) != snapshot
            ):
                raise ValueError("案例来源或审核已变化")
            db.execute(
                "INSERT INTO case_files(run,archive,review) VALUES(?,?,?) "
                "ON CONFLICT(run) DO UPDATE SET archive=excluded.archive,review=excluded.review",
                (first.run, archive, review),
            )

    def append_review(
        self,
        snapshot: ReviewSource,
        run: str,
        decision: str,
        source: str,
        action: str,
        retention_days: int,
    ) -> None:
        """写入前在同一事务内重查所有批次和审核，防止恢复或并发改判。"""
        _check_id(decision)
        if not any(batch.run == run for batch in snapshot.runs):
            raise ValueError("审核批次不符")
        alias = snapshot.runs[0].alias
        with _lock, self._transaction() as db:
            if not self._current(db, alias, retention_days) or _load_source(db, alias) != snapshot:
                raise ValueError("审核资料已变化")
            db.execute("""
                CREATE TABLE IF NOT EXISTS reviews (
                    id INTEGER PRIMARY KEY,
                    run TEXT NOT NULL REFERENCES runs(run) ON DELETE CASCADE,
                    decision TEXT NOT NULL, source TEXT NOT NULL, action TEXT NOT NULL
                ) STRICT
            """)
            db.execute("CREATE INDEX IF NOT EXISTS reviews_by_run ON reviews(run)")
            db.execute(
                "INSERT INTO reviews(run, decision, source, action) VALUES(?,?,?,?)",
                (run, decision, source, action),
            )
