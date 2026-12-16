"""单进程共享一个本机 SQLite 连接，事务和最后一次关闭互斥。"""

import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import RLock

from backend.config import Settings
from backend.logger import get_logger, log_operation

from .job_transaction import JobConflictError, JobTransaction

_logger = get_logger("jobs")
_lock = RLock()


class JobCommitUnknownError(RuntimeError):
    """未能确认提交结果。重新读取已知编号核对，不能自动重写。"""


def _connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        if db.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
            raise RuntimeError("岗位库需要外键支持")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0 and not db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
            schema = Path(__file__).with_name("job-schema.sql").read_text(encoding="utf-8")
        elif version in (1, 2):
            db.execute(
                """SELECT j.job_id, s.source_id, p.snapshot_id, v.verification_id, r.other_job_id
                   FROM jobs j, sources s, snapshots p, verifications v, relations r LIMIT 0"""
            )
            schema = ""
        else:
            raise RuntimeError("不支持该岗位库版本")
        if version < 2:
            moves = Path(__file__).with_name("source-moves.sql").read_text(encoding="utf-8")
            db.executescript("BEGIN IMMEDIATE;\n" + schema + "\n" + moves)
            db.commit()
        else:
            db.execute(
                """SELECT move_id, source_id, from_job_id, to_job_id, recorded_at
                   FROM source_moves LIMIT 0"""
            )
        return db
    except BaseException:
        db.close()
        raise


def _commit(db: sqlite3.Connection) -> None:
    """只有确认事务还在且回滚成功，才能认定提交失败。"""
    try:
        db.commit()
        if db.in_transaction:
            raise sqlite3.OperationalError("岗位库事务未提交")
    except sqlite3.Error as exc:
        try:
            if not db.in_transaction:
                raise JobCommitUnknownError("提交结果待核实，请按编号回查") from exc
            db.rollback()
        except sqlite3.Error as rollback_error:
            raise JobCommitUnknownError("无法确认回滚，请重新打开岗位库核对") from rollback_error
        raise


@dataclass(slots=True, repr=False)
class JobStore:
    """由 open_job_store 管理，调用方仅在上下文内使用。"""

    _path: Path
    _db: sqlite3.Connection
    _users: int = 0

    @contextmanager
    def transaction(self) -> Iterator[JobTransaction]:
        """同一事务内先查再写。正常退出才提交，异常退出回滚整批。"""
        with _lock, log_operation(_logger, "岗位库事务", expected=(JobConflictError,)) as stats:
            if not self._users:
                raise RuntimeError("岗位库连接已释放")
            db = self._db
            if db.in_transaction:
                raise JobConflictError("不支持嵌套事务")
            before = db.total_changes
            tx = JobTransaction(db)
            try:
                db.execute("BEGIN IMMEDIATE")
                yield tx
                stats["变更数"] = db.total_changes - before
            except BaseException as exc:
                db.rollback()
                if isinstance(exc, sqlite3.IntegrityError):
                    raise JobConflictError("编号重复或关联记录不匹配") from exc
                raise
            else:
                _commit(db)
            finally:
                tx._finish()


_active: JobStore | None = None


@contextmanager
def open_job_store(settings: Settings) -> Iterator[JobStore]:
    """按配置共享活动岗位库，使用期间拒绝切换数据库文件。"""
    global _active
    path = settings.jobs.path or Path.home() / ".jobpilot" / "jobs.sqlite3"
    with _lock:
        if _active is None:
            with log_operation(_logger, "岗位库初始化", error_level=logging.CRITICAL):
                _active = JobStore(path, _connect(path))
        elif _active._path != path:
            _logger.warning("岗位库路径与活动连接冲突")
            raise JobConflictError("请在所有使用者退出后切换岗位库")
        else:
            _logger.debug("复用岗位库连接")
        store = _active
        store._users += 1
    try:
        yield store
    finally:
        with _lock:
            store._users -= 1
            if not store._users:
                try:
                    with log_operation(_logger, "关闭岗位库", level=logging.DEBUG):
                        store._db.close()
                finally:
                    _active = None
