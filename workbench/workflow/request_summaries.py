"""本机监测台专用摘要。未生成任务快照的只读请求也能按原编号查看。"""

import re

from .task_store import TASK_ID_PATTERN, lock_task_store, read_task_store

_LIMIT = 4000


def save_request_summary(request_id: str, summary: str) -> None:
    if not re.fullmatch(TASK_ID_PATTERN, request_id) or not summary.strip():
        raise ValueError("摘要或请求编号无效")
    with lock_task_store() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS request_summaries (
            request_id TEXT PRIMARY KEY, summary TEXT NOT NULL
        ) STRICT""")
        db.execute(
            "INSERT INTO request_summaries VALUES (?, ?) ON CONFLICT(request_id) DO NOTHING",
            (request_id, summary),
        )
        db.execute(
            """DELETE FROM request_summaries WHERE rowid <= (
                SELECT rowid FROM request_summaries ORDER BY rowid DESC LIMIT 1 OFFSET ?
            )""",
            (_LIMIT,),
        )


def read_request_summaries() -> dict[str, str]:
    with read_task_store() as db:
        if (
            db is None
            or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='request_summaries'"
            ).fetchone()
        ):
            return {}
        return {
            key: text
            for key, text in db.execute(
                "SELECT request_id, summary FROM request_summaries ORDER BY rowid DESC LIMIT ?",
                (_LIMIT,),
            )
            if re.fullmatch(TASK_ID_PATTERN, key) and text.strip()
        }
