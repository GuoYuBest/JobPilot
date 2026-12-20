"""本机工作区的独立样本库。只接收采集边界已筛选并序列化的 JSON。"""

import hashlib
import os
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from time import time

_lock = Lock()
_connection: sqlite3.Connection | None = None
_users: set["SampleStore"] = set()


def _get_sample_path() -> Path:
    root = os.path.normcase(str(Path(__file__).resolve().parents[2]))
    workspace = hashlib.sha256(root.encode()).hexdigest()
    return Path.home() / ".jobpilot" / "capture" / f"{workspace}.sqlite3"


def _connect() -> sqlite3.Connection:
    path = _get_sample_path()
    if path.parent.resolve() != path.parent.absolute():
        raise OSError("样本目录不允许重定向")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    for suffix in ("", "-journal", "-wal", "-shm"):
        target = path.with_name(path.name + suffix)
        if (
            target.is_symlink()
            or target.is_junction()
            or (target.exists() and (not target.is_file() or target.stat().st_nlink != 1))
        ):
            raise OSError("样本库需要独立文件")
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


class SampleStore:
    def __init__(self) -> None:
        self._active: dict[str, str] = {}

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        # 调用方持锁到提交后再更新活动批次，避免回滚时两者不一致。
        if self not in _users or _connection is None:
            raise RuntimeError("样本库未打开")
        with _connection as db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def _prune(db: sqlite3.Connection, retention_days: int) -> int:
        if type(retention_days) is not int or not 1 <= retention_days <= 365:
            raise ValueError("样本保留天数无效")
        active = {alias for user in _users for alias in user._active.values()}
        expired = db.execute(
            "SELECT alias FROM runs GROUP BY alias HAVING MAX(updated_at) <= ?",
            (time() - retention_days * 86400,),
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
