"""记录桌面主 Codex 已核对的本地提交、独测与审查。"""

import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal, Self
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
from .task_store import TaskConflictError, lock_task_store, read_task_snapshots, read_task_store

_ROOT = Path(__file__).resolve().parents[2]
_MAX_BYTES = 8192
type _Count = Annotated[int, Field(ge=1, le=2**53 - 1)]


def _require_true(value: object) -> bool:
    if value is not True:
        raise ValueError("需要明确通过声明")
    return value


type _Confirmed = Annotated[Literal[True], BeforeValidator(_require_true)]


class _DeliveryEvidence(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid", hide_input_in_errors=True)

    commit_id: str = Field(pattern=r"^[0-9a-f]{40}$")
    summary: str = Field(min_length=1, max_length=240)
    python_tests: _Count | None = None
    frontend_tests: _Count | None = None
    browser_verified: _Confirmed | None = None
    review_passed: _Confirmed

    @field_validator("summary")
    @classmethod
    def validate_summary(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("需要非空摘要")
        return check_text(value).strip()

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


def _require_desktop() -> None:
    if Path.cwd() != _ROOT or CHILD_MARKER in os.environ or in_evaluation():
        raise PermissionError("只允许桌面主入口登记")
    try:
        UUID(os.environ.get("CODEX_THREAD_ID", ""))
    except ValueError:
        raise PermissionError("无法核对桌面会话") from None
    settings = get_development_settings()
    if not settings.enabled or settings.auto_route or settings.agent_provider != "codex":
        raise PermissionError("未启用桌面直接开发")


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


def read_desktop_deliveries() -> tuple[list[DesktopDelivery], int]:
    """在只读连接上读取登记，旧库无表视为空，坏行单列。"""
    with read_task_store() as db:
        if (
            db is None
            or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='desktop_deliveries'"
            ).fetchone()
        ):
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


def record_desktop_delivery(registration: DesktopRegistration) -> tuple[DesktopDelivery, bool]:
    """登记当前非空提交，返回记录和是否新登记。"""
    _require_desktop()
    _check_commit(registration.commit_id)
    evidence = registration.model_dump(exclude={"real_task"})
    delivery = DesktopDelivery(**evidence, recorded_at=datetime.now(UTC))
    snapshot = delivery.model_dump_json()
    digest = hashlib.sha256(snapshot.encode("utf-8")).digest()
    with lock_task_store() as db:
        if any(
            task and task.delivery and task.delivery.commit_id == delivery.commit_id
            for task in read_task_snapshots()
        ):
            raise TaskConflictError("该提交已有工作台交付确认")
        db.execute("""CREATE TABLE IF NOT EXISTS desktop_deliveries (
            commit_id TEXT PRIMARY KEY NOT NULL, snapshot TEXT NOT NULL, digest BLOB NOT NULL
        ) STRICT""")
        cursor = db.execute(
            "INSERT INTO desktop_deliveries VALUES (?, ?, ?) ON CONFLICT(commit_id) DO NOTHING",
            (delivery.commit_id, snapshot, digest),
        )
        if cursor.rowcount == 1:
            return delivery, True
        row = db.execute(
            "SELECT CAST(commit_id AS BLOB), CAST(snapshot AS BLOB), digest "
            "FROM desktop_deliveries WHERE commit_id = ?",
            (delivery.commit_id,),
        ).fetchone()
        if row is None:
            raise sqlite3.DatabaseError("无法核实已有登记")
    try:
        existing = _decode_delivery(*row)
    except (ValueError, RecursionError):
        raise sqlite3.DatabaseError("无法核实已有登记") from None
    if evidence != existing.model_dump(exclude={"recorded_at"}):
        raise TaskConflictError("同一提交的交付依据不一致")
    return existing, False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.parse_args()
    try:
        payload = sys.stdin.buffer.read(_MAX_BYTES + 1)
        if len(payload) > _MAX_BYTES:
            raise ValueError("登记内容超限")
        registration = DesktopRegistration.model_validate(
            parse_unique_json(payload.decode("utf-8-sig"))
        )
        delivery, is_new = record_desktop_delivery(registration)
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
                "delivery": delivery.model_dump(mode="json"),
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
