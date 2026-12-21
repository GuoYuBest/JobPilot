"""工作区独立的 JP 复盘库。一个请求一条时间线，筛选决定不随补判重置。"""

import hashlib
import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Lock
from typing import Literal

from pydantic import TypeAdapter

from .evaluation_store import get_evaluation_path
from .issue_records import Decision, IssueCase, Timeline

_LOCK = Lock()
_DECISION = TypeAdapter(Decision)
_COLUMNS = "request_id, round_id, case_id, snapshot, decision"


def issue_path() -> Path:
    root = os.path.normcase(str(Path(__file__).resolve().parents[2]))
    workspace = hashlib.sha256(root.encode()).hexdigest()
    return Path.home() / ".jobpilot" / "evaluation-issues" / workspace / "issues.sqlite3"


@contextmanager
def _store(mode: Literal["ro", "rw", "rwc"]) -> Iterator[sqlite3.Connection | None]:
    # 锁覆盖整个短事务，进程内只有一个活动连接。跨进程先取得写锁再核对旧值。
    with _LOCK:
        path = issue_path()
        if mode != "rwc" and not path.parent.exists():
            if path.parent.resolve() != path.parent.absolute():
                raise OSError("评测库不允许重定向")
            yield None
            return
        if get_evaluation_path(path.parent, "issues.sqlite3") != path:
            raise ValueError("复盘库路径无效")
        if mode != "rwc" and not path.exists():
            yield None
            return
        with closing(sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True)) as db, db:
            db.execute("PRAGMA trusted_schema=OFF")
            if mode != "ro":
                db.execute("BEGIN IMMEDIATE")
            if mode == "rwc":
                db.execute("""CREATE TABLE IF NOT EXISTS issues (
                    request_id TEXT PRIMARY KEY, round_id TEXT NOT NULL, case_id TEXT NOT NULL,
                    snapshot TEXT NOT NULL, decision TEXT NOT NULL DEFAULT 'pending'
                        CHECK (decision IN ('pending', 'keep', 'dismiss')),
                    UNIQUE(round_id, case_id)
                ) STRICT""")
            yield db


def _decode(row: tuple[str, str, str, str, str]) -> tuple[IssueCase, Decision]:
    record = IssueCase.model_validate_json(row[3])
    if row[:3] != (record.request_id, record.round_id, record.case):
        raise ValueError("复盘记录身份不一致")
    return record, _DECISION.validate_python(row[4], strict=True)


def _merge_timeline(old: Timeline, new: Timeline, resumed: bool) -> Timeline:
    # 日志轮转后补判可能只读到部分事件。只有明确缺失时允许补齐，按顺序保留重复项。
    if old == new:
        return old
    if not (old.gaps or new.gaps or resumed):
        raise ValueError("复盘证据冲突")
    shorter, longer = (old, new) if len(old.events) <= len(new.events) else (new, old)
    it = iter(longer.events)
    if not all(event in it for event in shorter.events):
        raise ValueError("复盘事件冲突")
    if not resumed and old.findings != new.findings:
        raise ValueError("复盘缺陷记录冲突")
    if resumed:
        if new.findings[: len(old.findings)] != old.findings:
            raise ValueError("续答缺少原复盘记录")
        return new.model_copy(update={"events": longer.events})
    if len(old.events) == len(new.events):
        return new if len(new.gaps) < len(old.gaps) else old
    if not shorter.gaps:
        raise ValueError("完整复盘记录不能被替换")
    return longer


def _merge(old: IssueCase, new: IssueCase) -> IssueCase:
    if (old.request_id, old.round_id, old.case) != (new.request_id, new.round_id, new.case):
        raise ValueError("复盘请求和轮次题号冲突")
    resumed = old.result == "blocked" and new.mode == "resume" and new.revision > old.revision
    timeline = _merge_timeline(old.timeline, new.timeline, resumed)
    if not resumed:
        excluded = {"timeline", "result", "fixed", "retained"}
        if old.model_dump(exclude=excluded) != new.model_dump(exclude=excluded):
            raise ValueError("复盘来源冲突")
        if new.result == "pending":
            new = old
        elif old.result != "pending" and (old.result, old.fixed, old.retained) != (
            new.result,
            new.fixed,
            new.retained,
        ):
            raise ValueError("复盘判分冲突")
    return new.model_copy(update={"timeline": timeline})


def save_case(record: IssueCase, *, existing_only: bool = False) -> bool:
    """首次采集或补齐证据返回 True。无问题时只补判已有记录，不建库或新增。"""
    key = (record.request_id, record.round_id, record.case)
    with _store("rw" if existing_only else "rwc") as db:
        if db is None:
            return False
        row = db.execute(
            f"SELECT {_COLUMNS} FROM issues WHERE request_id=? OR (round_id=? AND case_id=?)",
            key,
        ).fetchone()
        if row is None:
            if existing_only:
                return False
            db.execute(
                "INSERT INTO issues(request_id,round_id,case_id,snapshot) VALUES (?,?,?,?)",
                (*key, record.model_dump_json()),
            )
            return True
        old, _ = _decode(row)
        merged = _merge(old, record)
        if merged == old:
            return False
        db.execute(
            "UPDATE issues SET snapshot=? WHERE request_id=?",
            (merged.model_dump_json(), record.request_id),
        )
        return True


def list_cases() -> list[tuple[IssueCase, Decision]]:
    with _store("ro") as db:
        if db is None:
            return []
        return [_decode(row) for row in db.execute(f"SELECT {_COLUMNS} FROM issues ORDER BY rowid")]


def read_issue_history() -> tuple[list[tuple[IssueCase, Decision]], int]:
    """只读展示允许跳过单条损坏的快照。原审核入口仍要求整库可核验。"""
    cases: list[tuple[IssueCase, Decision]] = []
    skipped = 0
    with _store("ro") as db:
        if db is not None:
            for row in db.execute(f"SELECT {_COLUMNS} FROM issues ORDER BY rowid"):
                try:
                    record = _decode(row)
                except (ValueError, TypeError, RecursionError):
                    skipped += 1
                else:
                    cases.append(record)
    return cases, skipped


def decide(request_id: str, decision: Decision) -> None:
    """人工筛选仅修改本库已有记录的标记。"""
    _DECISION.validate_python(decision, strict=True)
    with _store("rw") as db:
        if db is not None:
            result = db.execute(
                "UPDATE issues SET decision=? WHERE request_id=?", (decision, request_id)
            )
            if result.rowcount == 1:
                return
        raise ValueError("未找到复盘记录")
