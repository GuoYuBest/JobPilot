"""本机开发检索回执。仅保留版本标识、显式反馈及角色结果，不保存任务正文。"""

import json
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from pathlib import Path
from threading import RLock
from time import time
from uuid import uuid4

from backend.config import get_development_settings
from workbench.capture import sample_store

from .sources import Entry

_lock = RLock()


def home() -> Path:
    workspace = sample_store._get_sample_path()
    folder = workspace.parent / "knowledge" / workspace.stem
    if folder.resolve() != folder.absolute():
        raise OSError("知识目录经过重定向")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder


@contextmanager
def _store() -> Iterator[sqlite3.Connection]:
    with _lock:
        path = home() / "usage.sqlite3"
        for suffix in ("", "-journal", "-wal", "-shm"):
            f = path.with_name(path.name + suffix)
            if f.is_symlink() or (f.exists() and f.stat().st_nlink != 1):
                raise OSError("回执路径无效")
        with closing(sqlite3.connect(path, timeout=2)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS usage (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, created REAL NOT NULL,
                versions TEXT NOT NULL,
                provided INTEGER NOT NULL, result TEXT, selected TEXT, vote TEXT)""")
            days = get_development_settings().capture.retention_days
            db.execute("DELETE FROM usage WHERE created<?", (time() - days * 86400,))
            yield db


def record(owner: str, items: Sequence[Entry], *, provided: bool, result: str | None = None) -> str:
    receipt = uuid4().hex
    versions = json.dumps({item.id: item.version for item in items})
    with _store() as db:
        db.execute(
            "INSERT INTO usage VALUES(?,?,?,?,?,?,NULL,NULL)",
            (receipt, owner, time(), versions, int(provided and bool(items)), result),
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
