"""本机开发检索回执。仅保留版本标识、显式反馈及角色结果，不保存任务正文。"""

import json
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from pathlib import Path
from threading import RLock
from time import time
from typing import Literal
from uuid import uuid4

from backend.config import get_development_settings
from workbench.capture import sample_store

from .sources import Entry

_lock = RLock()
type Trigger = Literal["manual", "start", "failure"]


def home(*, create: bool = True) -> Path:
    workspace = sample_store._get_sample_path()
    folder = workspace.parent / "knowledge" / workspace.stem
    if folder.resolve() != folder.absolute():
        raise OSError("知识目录经过重定向")
    if create:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder


def _path(*, create: bool) -> Path:
    path = home(create=create) / "usage.sqlite3"
    for suffix in ("", "-journal", "-wal", "-shm"):
        f = path.with_name(path.name + suffix)
        if (
            f.is_symlink()
            or f.is_junction()
            or (f.exists() and (not f.is_file() or f.stat().st_nlink != 1))
        ):
            raise OSError("回执路径无效")
    return path


def _columns(db: sqlite3.Connection) -> set[str]:
    return {row[1] for row in db.execute("PRAGMA table_info(usage)")}


def observations(since: float, *, owners: Sequence[str] | None = None) -> Iterator[sqlite3.Row]:
    """旧回执的耗时保留为空，查看统计不建库、不迁移、不清理。"""
    if owners is not None and not owners:
        return
    with _lock:
        path = _path(create=False)
        if not path.exists():
            return
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.row_factory = sqlite3.Row
            columns = _columns(db)
            timing = "latency_ms" if "latency_ms" in columns else "NULL AS latency_ms"
            trigger = "trigger_kind" if "trigger_kind" in columns else "NULL AS trigger_kind"
            owner_filter = " AND owner IN (" + ",".join("?" for _ in owners) + ")" if owners else ""
            yield from db.execute(
                "SELECT owner, created, versions, provided, result, selected, vote, "
                + timing
                + ", "
                + trigger
                + " FROM usage WHERE created>=?"
                + owner_filter,
                (since, *(owners or ())),
            )


@contextmanager
def _store() -> Iterator[sqlite3.Connection]:
    with _lock:
        path = _path(create=True)
        with closing(sqlite3.connect(path, timeout=2)) as db, db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS usage (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, created REAL NOT NULL,
                versions TEXT NOT NULL,
                provided INTEGER NOT NULL, result TEXT, selected TEXT, vote TEXT,
                latency_ms REAL)""")
            columns = _columns(db)
            if "latency_ms" not in columns:
                db.execute("ALTER TABLE usage ADD COLUMN latency_ms REAL")
            if "trigger_kind" not in columns:
                db.execute("ALTER TABLE usage ADD COLUMN trigger_kind TEXT")
            days = get_development_settings().capture.retention_days
            db.execute("DELETE FROM usage WHERE created<?", (time() - days * 86400,))
            yield db


def record(
    owner: str,
    items: Sequence[Entry],
    *,
    provided: bool,
    result: str | None = None,
    latency_ms: float | None = None,
    trigger: Trigger = "manual",
) -> str:
    receipt = uuid4().hex
    versions = json.dumps({item.id: item.version for item in items})
    with _store() as db:
        db.execute(
            "INSERT INTO usage(id,owner,created,versions,provided,result,latency_ms,trigger_kind) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (
                receipt,
                owner,
                time(),
                versions,
                int(provided and bool(items)),
                result,
                latency_ms,
                trigger,
            ),
        )
    return receipt


def respond(owner: str, receipt: str, entry: Entry | None, vote: str) -> None:
    if vote not in {"helpful", "unhelpful", "unused"} or (entry is None) != (vote == "unused"):
        raise ValueError("请提供真实采纳情况")
    with _store() as db:
        row = db.execute(
            "SELECT versions FROM usage WHERE id=? AND owner=? AND provided=1", (receipt, owner)
        ).fetchone()
        if not row or (entry and json.loads(row[0]).get(entry.id) != entry.version):
            raise ValueError("反馈版本无效")
        cursor = db.execute(
            "UPDATE usage SET selected=?,vote=? WHERE id=? AND vote IS NULL",
            (entry.version if entry else None, vote, receipt),
        )
        if cursor.rowcount != 1:
            raise ValueError("已反馈")


def stats() -> dict[str, int]:
    with _store() as db:
        row = db.execute("""SELECT count(*),sum(versions!='{}'),sum(provided),count(selected),
            sum(vote='helpful'),sum(vote='unhelpful'),sum(result='completed'),
            sum(result='failed') FROM usage""").fetchone()
        return dict(
            zip(
                (
                    "queries",
                    "matched",
                    "provided",
                    "adopted",
                    "helpful",
                    "unhelpful",
                    "completed",
                    "failed",
                ),
                (n or 0 for n in row),
                strict=True,
            )
        )


def votes() -> dict[str, float]:
    with _store() as db:
        return dict(
            db.execute("""SELECT selected,
           (sum(vote='helpful')-sum(vote='unhelpful'))*0.04/(count(*)+2)
           FROM usage WHERE selected IS NOT NULL GROUP BY selected""")
        )
