"""记录桌面主 Codex 的开发任务及已核对的交付。"""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal, NamedTuple, Self
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from backend.config import get_development_settings
from workbench.capture.desktop_source import check_text
from workbench.models.codex_workspace import CHILD_MARKER, in_evaluation
from workbench.monitor.backend.json_body import parse_unique_json

from .confirm_delivery import _check_commit
from .task_store import (
    TASK_ID_PATTERN,
    TaskConflictError,
    lock_task_store,
    read_task_snapshots,
    read_task_store,
)

_ROOT = Path(__file__).resolve().parents[2]
_MAX_BYTES = 8192
_COMMIT_ID_PATTERN = r"[0-9a-f]{40}"
_DESKTOP_MODEL = ConfigDict(frozen=True, strict=True, extra="forbid", hide_input_in_errors=True)
type _Count = Annotated[int, Field(ge=1, le=2**53 - 1)]
type _TaskId = Annotated[str, Field(pattern=f"^{TASK_ID_PATTERN}$")]
type _EndStatus = Literal["failed", "cancelled", "unconfirmed"]
type _TaskStatus = Literal["started", "completed"] | _EndStatus


def _require_true(value: object) -> bool:
    if value is not True:
        raise ValueError("需要明确通过声明")
    return value


type _Confirmed = Annotated[Literal[True], BeforeValidator(_require_true)]


def _validate_summary(value: str) -> str:
    if not value.strip():
        raise ValueError("需要非空摘要")
    return check_text(value).strip()


class _DeliveryEvidence(BaseModel):
    model_config = _DESKTOP_MODEL

    commit_id: str = Field(pattern=f"^{_COMMIT_ID_PATTERN}$")
    summary: str = Field(min_length=1, max_length=240)
    python_tests: _Count | None = None
    frontend_tests: _Count | None = None
    browser_verified: _Confirmed | None = None
    review_passed: _Confirmed

    @field_validator("summary")
    @classmethod
    def validate_summary(cls, value: str) -> str:
        return _validate_summary(value)

    @model_validator(mode="after")
    def validate_evidence(self) -> Self:
        if self.python_tests is None and self.frontend_tests is None and not self.browser_verified:
            raise ValueError("缺少独立验证结果")
        return self


class DesktopDelivery(_DeliveryEvidence):
    """独立于工作台任务，只表示本机桌面入口登记的交付依据。"""

    recorded_at: AwareDatetime


class DesktopRegistration(_DeliveryEvidence):
    real_task: _Confirmed
    task_id: _TaskId | None = None


class DesktopTaskStart(BaseModel):
    model_config = _DESKTOP_MODEL

    task_id: _TaskId
    summary: Annotated[str, Field(min_length=1, max_length=240)]
    real_task: _Confirmed

    @field_validator("summary")
    @classmethod
    def validate_summary(cls, value: str) -> str:
        return _validate_summary(value)


class DesktopTaskFinish(BaseModel):
    model_config = _DESKTOP_MODEL

    task_id: _TaskId
    status: _EndStatus


class DesktopTask(BaseModel):
    """可展示的桌面生命周期。没有终态时仅表明已有开工记录。"""

    model_config = _DESKTOP_MODEL

    task_id: _TaskId
    summary: Annotated[str, Field(min_length=1, max_length=240)]
    status: _TaskStatus
    started_at: AwareDatetime
    finished_at: AwareDatetime | None
    elapsed_ms: Annotated[int, Field(ge=0, le=2**53 - 1)] | None
    delivery: DesktopDelivery | None

    @field_validator("summary")
    @classmethod
    def validate_summary(cls, value: str) -> str:
        return _validate_summary(value)

    @model_validator(mode="after")
    def check_lifecycle(self) -> Self:
        if (
            (self.status == "started") != (self.finished_at is None)
            or (self.status == "completed") != (self.delivery is not None)
            or (self.delivery and self.finished_at != self.delivery.recorded_at)
        ):
            raise ValueError("桌面任务状态与结束记录不符")
        return self


class _TaskRow(NamedTuple):
    task_id: bytes
    owner: bytes
    summary: bytes
    status: bytes
    started_at: bytes
    finished_at: bytes | None
    commit_id: bytes | None


_TASK_COLUMNS = """CAST(task_id AS BLOB), CAST(owner AS BLOB), CAST(summary AS BLOB),
    CAST(status AS BLOB), CAST(started_at AS BLOB), CAST(finished_at AS BLOB),
    CAST(commit_id AS BLOB)"""


def _require_desktop() -> str:
    if Path.cwd() != _ROOT or CHILD_MARKER in os.environ or in_evaluation():
        raise PermissionError("只允许桌面主入口登记")
    try:
        owner = UUID(os.environ.get("CODEX_THREAD_ID", "")).hex
    except ValueError:
        raise PermissionError("无法核对桌面会话") from None
    settings = get_development_settings()
    if not settings.enabled or settings.auto_route or settings.agent_provider != "codex":
        raise PermissionError("未启用桌面直接开发")
    return owner


def _decode_delivery(commit_id: bytes, snapshot: bytes, digest: bytes) -> DesktopDelivery:
    if not isinstance(snapshot, bytes) or hashlib.sha256(snapshot).digest() != digest:
        raise ValueError("交付记录校验失败")
    data = parse_unique_json(snapshot.decode("utf-8"))
    if not isinstance(data, dict) or set(data) != DesktopDelivery.model_fields.keys():
        raise ValueError("交付记录字段不完整")
    delivery = DesktopDelivery.model_validate_json(snapshot)
    if delivery.commit_id.encode("ascii") != commit_id:
        raise ValueError("交付提交与索引不符")
    return delivery


def _has_table(db: sqlite3.Connection, name: str) -> bool:
    return (
        db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
        is not None
    )


def _read_deliveries(db: sqlite3.Connection) -> tuple[list[DesktopDelivery], int]:
    if not _has_table(db, "desktop_deliveries"):
        return [], 0
    rows = db.execute(
        "SELECT CAST(commit_id AS BLOB), CAST(snapshot AS BLOB), digest "
        "FROM desktop_deliveries ORDER BY rowid DESC"
    ).fetchall()
    deliveries = []
    skipped = 0
    for row in rows:
        try:
            deliveries.append(_decode_delivery(*row))
        except (ValueError, RecursionError):
            skipped += 1
    return deliveries, skipped


def read_desktop_deliveries() -> tuple[list[DesktopDelivery], int]:
    """在只读连接上读取所有交付登记，保持原读取语义。"""
    with read_task_store() as db:
        return _read_deliveries(db) if db is not None else ([], 0)


def _decode_task(
    row: _TaskRow, delivery: DesktopDelivery | None, *, allow_unconfirmed_delivery: bool = False
) -> DesktopTask:
    if UUID(row.owner.decode()).hex.encode() != row.owner:
        raise ValueError("桌面任务的会话编号无效")
    if delivery is not None and delivery.commit_id.encode() != row.commit_id:
        raise ValueError("桌面任务的交付记录不符")
    status = row.status.decode()
    started = datetime.fromisoformat(row.started_at.decode())
    finished = datetime.fromisoformat(row.finished_at.decode()) if row.finished_at else None
    if (
        allow_unconfirmed_delivery
        and status == "completed"
        and (delivery is None or delivery.recorded_at != finished)
    ):
        if row.commit_id is None or not re.fullmatch(_COMMIT_ID_PATTERN, row.commit_id.decode()):
            raise ValueError("桌面任务的交付编号无效")
        status = "unconfirmed"
        delivery = None
    elif delivery is None and row.commit_id is not None:
        raise ValueError("桌面任务的交付记录缺失")
    elapsed_ms = None
    if finished is not None and started.tzinfo is not None and finished.tzinfo is not None:
        delta = finished - started
        if delta >= timedelta(0):
            elapsed_ms = delta // timedelta(milliseconds=1)
    return DesktopTask.model_validate(
        {
            "task_id": row.task_id.decode(),
            "summary": row.summary.decode(),
            "status": status,
            "started_at": started,
            "finished_at": finished,
            "elapsed_ms": elapsed_ms,
            "delivery": delivery,
        }
    )


def _read_activity(
    db: sqlite3.Connection,
) -> tuple[list[DesktopDelivery], list[DesktopTask], int]:
    deliveries, skipped = _read_deliveries(db)
    if not _has_table(db, "desktop_tasks"):
        return deliveries, [], skipped
    by_commit = {receipt.commit_id.encode(): receipt for receipt in deliveries}
    linked_commits = set()
    tasks = []
    rows = db.execute(f"SELECT {_TASK_COLUMNS} FROM desktop_tasks ORDER BY rowid DESC")
    for values in rows:
        try:
            row = _TaskRow(*values)
            delivery = by_commit.get(row.commit_id) if row.commit_id is not None else None
            task = _decode_task(row, delivery, allow_unconfirmed_delivery=True)
        except (ValueError, RecursionError):
            skipped += 1
            continue
        if task.delivery:
            linked_commits.add(task.delivery.commit_id)
        tasks.append(task)
    return (
        [receipt for receipt in deliveries if receipt.commit_id not in linked_commits],
        tasks,
        skipped,
    )


def read_desktop_activity() -> tuple[list[DesktopDelivery], list[DesktopTask], int]:
    """从同一只读快照返回未关联交付、桌面任务及损坏记录数。"""
    with read_task_store() as db:
        if db is None:
            return [], [], 0
        with db:
            db.execute("BEGIN")
            return _read_activity(db)


def _create_desktop_tasks(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS desktop_tasks (
        task_id TEXT PRIMARY KEY NOT NULL, owner TEXT NOT NULL, summary TEXT NOT NULL,
        status TEXT NOT NULL
            CHECK(status IN ('started', 'completed', 'failed', 'cancelled', 'unconfirmed')),
        started_at TEXT NOT NULL, finished_at TEXT, commit_id TEXT UNIQUE,
        CHECK((status = 'started') = (finished_at IS NULL)),
        CHECK((status = 'completed') = (commit_id IS NOT NULL))
    ) STRICT""")


def _fetch_desktop_task(db: sqlite3.Connection, task_id: str, owner: str) -> DesktopTask | None:
    if not _has_table(db, "desktop_tasks"):
        return None
    values = db.execute(
        f"SELECT {_TASK_COLUMNS} FROM desktop_tasks WHERE task_id = ?", (task_id,)
    ).fetchone()
    if values is None:
        return None
    row = _TaskRow(*values)
    if row.owner != owner.encode():
        raise TaskConflictError("任务属于其他桌面会话")
    try:
        delivery = _fetch_delivery(db, row.commit_id.decode()) if row.commit_id else None
        return _decode_task(row, delivery)
    except (ValueError, RecursionError):
        raise sqlite3.DatabaseError("无法核实已有桌面任务") from None


def _require_task(db: sqlite3.Connection, task_id: str, owner: str) -> DesktopTask:
    task = _fetch_desktop_task(db, task_id, owner)
    if task is None:
        raise TaskConflictError("没有对应的桌面开工记录")
    return task


def start_desktop_task(request: DesktopTaskStart) -> tuple[DesktopTask, bool]:
    """记录同一任务的首个开工时刻，重试保留原记录。"""
    owner = _require_desktop()
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        _create_desktop_tasks(db)
        existing = _fetch_desktop_task(db, request.task_id, owner)
        if existing is not None:
            if existing.summary != request.summary:
                raise TaskConflictError("同一任务的开工摘要不一致")
            return existing, False
        started_at = datetime.now(UTC)
        db.execute(
            "INSERT INTO desktop_tasks VALUES (?, ?, ?, 'started', ?, NULL, NULL)",
            (request.task_id, owner, request.summary, started_at.isoformat()),
        )
        return _require_task(db, request.task_id, owner), True


def finish_desktop_task(request: DesktopTaskFinish) -> tuple[DesktopTask, bool]:
    """记录无交付的终态。成功终态必须随交付写入。"""
    owner = _require_desktop()
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        existing = _require_task(db, request.task_id, owner)
        if existing.status == request.status:
            return existing, False
        if existing.status != "started":
            raise TaskConflictError("任务已有不同终态")
        db.execute(
            "UPDATE desktop_tasks SET status = ?, finished_at = ? WHERE task_id = ?",
            (request.status, datetime.now(UTC).isoformat(), request.task_id),
        )
        return _require_task(db, request.task_id, owner), True


def _fetch_delivery(db: sqlite3.Connection, commit_id: str) -> DesktopDelivery | None:
    row = db.execute(
        "SELECT CAST(commit_id AS BLOB), CAST(snapshot AS BLOB), digest "
        "FROM desktop_deliveries WHERE commit_id = ?",
        (commit_id,),
    ).fetchone()
    try:
        return _decode_delivery(*row) if row else None
    except (ValueError, RecursionError):
        raise sqlite3.DatabaseError("无法核实已有登记") from None


def _record_delivery(
    db: sqlite3.Connection, delivery: DesktopDelivery
) -> tuple[DesktopDelivery, bool]:
    snapshot = delivery.model_dump_json()
    digest = hashlib.sha256(snapshot.encode("utf-8")).digest()
    db.execute("""CREATE TABLE IF NOT EXISTS desktop_deliveries (
        commit_id TEXT PRIMARY KEY NOT NULL, snapshot TEXT NOT NULL, digest BLOB NOT NULL
    ) STRICT""")
    cursor = db.execute(
        "INSERT INTO desktop_deliveries VALUES (?, ?, ?) ON CONFLICT(commit_id) DO NOTHING",
        (delivery.commit_id, snapshot, digest),
    )
    if cursor.rowcount == 1:
        return delivery, True
    existing = _fetch_delivery(db, delivery.commit_id)
    if existing is None:
        raise sqlite3.DatabaseError("无法核实已有登记")
    if delivery.model_dump(exclude={"recorded_at"}) != existing.model_dump(exclude={"recorded_at"}):
        raise TaskConflictError("同一提交的交付依据不一致")
    return existing, False


def record_desktop_delivery(registration: DesktopRegistration) -> tuple[DesktopDelivery, bool]:
    """登记当前非空提交，并按原任务编号同步确认成功终态。"""
    owner = _require_desktop()
    _check_commit(registration.commit_id)
    delivery = DesktopDelivery(
        **registration.model_dump(exclude={"real_task", "task_id"}), recorded_at=datetime.now(UTC)
    )
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        if any(
            task and task.delivery and task.delivery.commit_id == delivery.commit_id
            for task in read_task_snapshots()
        ):
            raise TaskConflictError("该提交已有工作台交付确认")
        task_id = registration.task_id
        if task_id is None:
            return _record_delivery(db, delivery)
        task = _require_task(db, task_id, owner)
        if (
            task.status == "completed"
            and task.delivery
            and task.delivery.commit_id == delivery.commit_id
        ):
            return _record_delivery(db, delivery)
        if task.status != "started":
            raise TaskConflictError("任务已有不同终态或交付提交")
        recorded, is_new = _record_delivery(db, delivery)
        if not is_new:
            raise TaskConflictError("该提交已有桌面交付登记")
        db.execute(
            "UPDATE desktop_tasks SET status = 'completed', finished_at = ?, commit_id = ? "
            "WHERE task_id = ?",
            (recorded.recorded_at.isoformat(), recorded.commit_id, task_id),
        )
        return recorded, True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("action", choices=("start", "finish"), nargs="?")
    args = parser.parse_args()
    try:
        payload = sys.stdin.buffer.read(_MAX_BYTES + 1)
        if len(payload) > _MAX_BYTES:
            raise ValueError("登记内容超限")
        data = parse_unique_json(payload.decode("utf-8-sig"))
        record: DesktopTask | DesktopDelivery
        if args.action == "start":
            record, is_new = start_desktop_task(DesktopTaskStart.model_validate(data))
        elif args.action == "finish":
            record, is_new = finish_desktop_task(DesktopTaskFinish.model_validate(data))
        else:
            record, is_new = record_desktop_delivery(DesktopRegistration.model_validate(data))
    except TaskConflictError:
        print('{"status":"conflict"}')
        return 1
    except (PermissionError, ValueError, RecursionError):
        print('{"status":"rejected"}')
        return 1
    except (OSError, sqlite3.Error, subprocess.SubprocessError):
        print('{"status":"unconfirmed"}')
        return 1
    print(
        json.dumps(
            {
                "status": "recorded" if is_new else "already_recorded",
                "task" if args.action else "delivery": record.model_dump(mode="json"),
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
