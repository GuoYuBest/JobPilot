"""只使用虚构开发请求、临时 SQLite 和本地 Python 进程。"""

import hashlib
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest

from workbench.workflow.entry import (
    ChatRequest,
    DevelopmentTask,
    get_development_task,
    list_development_task_ids,
)
from workbench.workflow.intent.task_state import TaskPersistenceError
from workbench.workflow.request_summaries import read_request_summaries
from workbench.workflow.task_store import (
    DecisionRecord,
    TaskConflictError,
    TaskSession,
    open_task_store,
    read_store_snapshot,
    read_task_snapshot,
    read_task_summaries,
    table_exists,
)


@pytest.fixture
def task_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "development.sqlite3"
    monkeypatch.setattr("workbench.workflow.task_store._get_task_path", lambda: path)
    return path


def _new_task() -> DevelopmentTask:
    return DevelopmentTask(request_id=uuid4().hex, request=ChatRequest(text="调整演示接口"))


def _replace_snapshot(request_id: str, data: dict[str, object]) -> None:
    snapshot = json.dumps(data)
    with open_task_store() as db:
        db.execute(
            "UPDATE tasks SET snapshot=?, digest=? WHERE request_id=?",
            (snapshot, hashlib.sha256(snapshot.encode()).digest(), request_id),
        )


def test_execution_handoff_is_durable_single_claim(task_path: Path) -> None:
    session = TaskSession(_new_task())
    session.save(status="waiting_confirmation", question="范围是什么？")
    revision = session.task.revision
    session.apply_decision(
        DecisionRecord(action="confirm", expected_revision=revision), "仅演示接口"
    )
    accepted = read_task_snapshot(session.request_id)
    assert accepted and accepted.revision == revision + 1
    assert accepted.execution_handoff and accepted.execution_handoff.claimed_at is None
    worker = TaskSession(accepted)
    worker.claim_execution(accepted.revision)
    claimed = read_task_snapshot(session.request_id)
    assert claimed and claimed.revision == accepted.revision + 1
    assert claimed.execution_handoff and claimed.execution_handoff.claimed_at
    assert claimed.clarifications == accepted.clarifications
    with pytest.raises(TaskConflictError):
        TaskSession(accepted).claim_execution(accepted.revision)
    assert read_task_snapshot(session.request_id) == claimed


def test_legacy_snapshot_upgrades_only_on_next_write(task_path: Path) -> None:
    session = TaskSession(_new_task())
    session.save(status="waiting_confirmation", question="哪个字段？")
    data = session.task.model_dump(mode="json", by_alias=True)
    assert data.pop("schema_version") == 1
    assert "source" not in data
    _replace_snapshot(session.request_id, data)
    original = task_path.read_bytes()
    restored = get_development_task(session.request_id)
    assert restored == read_task_snapshot(session.request_id) == session.task
    assert read_task_summaries() == ({}, 0)
    assert task_path.read_bytes() == original
    assert restored is not None
    assert restored.source is None
    TaskSession(restored).claim(restored.revision, "城市")
    with open_task_store() as db:
        assert db.execute(
            "SELECT revision, json_extract(snapshot, '$.schema_version'), "
            "json_extract(snapshot, '$.state.status'), json_type(snapshot, '$.source') FROM tasks"
        ).fetchone() == (2, 1, "ready", None)


@pytest.mark.parametrize("version", [2, -1, 1.0, True, None, "1"])
def test_reject_unknown_snapshot_version_even_with_valid_digest(
    task_path: Path, version: object
) -> None:
    session = TaskSession(_new_task())
    session.save(status="waiting_confirmation", question="哪个字段？")
    data = session.task.model_dump(mode="json", by_alias=True)
    data["schema_version"] = version
    _replace_snapshot(session.request_id, data)
    original = task_path.read_bytes()
    for read in (get_development_task, read_task_snapshot):
        with pytest.raises(ValueError, match="schema_version"):
            read(session.request_id)
    assert read_task_summaries() == ({}, 1)
    with pytest.raises(TaskConflictError):
        session.claim(1, "城市")
    assert task_path.read_bytes() == original


@pytest.mark.parametrize("damage", ["missing", "unknown", "bad_source"])
def test_reject_malformed_legacy_snapshot(task_path: Path, damage: str) -> None:
    session = TaskSession(_new_task())
    session.save(status="ready")
    data = session.task.model_dump(mode="json", by_alias=True, exclude={"schema_version"})
    if damage == "missing":
        del data["is_evaluation"]
    elif damage == "bad_source":
        data["source"] = "other"
    else:
        data["unexpected"] = True
    _replace_snapshot(session.request_id, data)
    with pytest.raises(ValueError):
        read_task_snapshot(session.request_id)


def test_read_snapshot_never_initializes_storage(task_path: Path) -> None:
    task = _new_task()
    with pytest.raises(ValueError):
        read_task_snapshot("../other")
    assert read_task_snapshot(task.request_id) is None
    assert not list_development_task_ids()
    assert read_task_summaries() == ({}, 0)
    assert read_request_summaries() == {}
    with read_store_snapshot() as snapshot:
        assert snapshot is None
    assert not task_path.exists()
    with open_task_store() as db:
        with patch("sqlite3.connect") as connect:
            assert read_task_snapshot(task.request_id) is None
            connect.assert_not_called()
        assert db.total_changes == 0
    with patch("sqlite3.connect", wraps=sqlite3.connect) as connect:
        assert read_task_snapshot(task.request_id) is None
        connect.assert_called_once_with(task_path.as_uri() + "?mode=ro", uri=True)


def test_table_exists_checks_literal_table_names_and_propagates_errors(task_path: Path) -> None:
    with open_task_store() as db:
        db.execute("""CREATE TABLE "team's tasks" (id INTEGER)""")
        db.execute("CREATE VIEW task_view AS SELECT request_id FROM tasks")
        assert table_exists(db, "team's tasks")
        assert not table_exists(db, "task_view")
        assert not table_exists(db, "missing' OR 1=1 --")
    with pytest.raises(sqlite3.ProgrammingError):
        table_exists(db, "tasks")


def test_store_snapshot_keeps_one_version_across_tables(task_path: Path) -> None:
    with closing(sqlite3.connect(task_path, isolation_level=None)) as writer:
        # 仅临时库使用 WAL，使另一连接能在两次读取之间完成提交。
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE runs (id INTEGER)")
        writer.execute("CREATE TABLE receipts (id INTEGER)")
        with read_store_snapshot() as db:
            assert db is not None
            assert db.execute("SELECT * FROM runs").fetchall() == []
            with writer:
                writer.execute("BEGIN")
                writer.execute("INSERT INTO runs VALUES (1)")
                writer.execute("INSERT INTO receipts VALUES (1)")
            assert db.execute("SELECT * FROM receipts").fetchall() == []
        with read_store_snapshot() as fresh:
            assert fresh is not None
            assert fresh.execute("SELECT * FROM receipts").fetchall() == [(1,)]
            assert not table_exists(fresh, "tasks")


@pytest.mark.parametrize("has_outer_transaction", [False, True])
def test_store_snapshot_only_ends_its_own_transaction(
    task_path: Path, has_outer_transaction: bool
) -> None:
    with open_task_store() as db:
        if has_outer_transaction:
            db.execute("BEGIN")
        with read_store_snapshot() as snapshot:
            assert snapshot is db and db.in_transaction
            # 在复用的可写连接模拟误写，验证退出时不会提交。
            db.execute("CREATE TABLE pending (id INTEGER)")
        assert db.in_transaction == has_outer_transaction
        assert table_exists(db, "pending") == has_outer_transaction
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            with read_store_snapshot() as snapshot:
                assert snapshot is db and db.in_transaction
                db.execute("SELECT * FROM missing")
        assert db.in_transaction == has_outer_transaction
        assert table_exists(db, "pending") == has_outer_transaction
        db.rollback()
        assert not table_exists(db, "pending")


@pytest.mark.parametrize("missing", ["timestamp", "authorized", "history"])
def test_restart_rejects_missing_decision_evidence(task_path: Path, missing: str) -> None:
    session = TaskSession(_new_task())
    session.save(status="waiting_confirmation", question="哪个字段？")
    session.apply_decision(
        DecisionRecord(action="cancel", expected_revision=session.task.revision), None
    )
    saved = session.task
    assert get_development_task(saved.request_id) == saved
    data = saved.model_dump(mode="json", by_alias=True)
    parent = data["request"] if missing == "history" else data["timeline"][0]
    del parent[missing]
    _replace_snapshot(saved.request_id, data)
    with pytest.raises(ValueError, match="快照"):
        get_development_task(saved.request_id)


def test_rejects_repair_rounds_without_evidence(task_path: Path) -> None:
    session = TaskSession(_new_task())
    with pytest.raises(TaskPersistenceError) as error:
        session.save(repair_rounds=2)
    assert "缺少批次" in str(error.value.__cause__)
    assert get_development_task(session.request_id) is None


def test_restart_keeps_original_id_pause_and_repair_count(task_path: Path) -> None:
    task = _new_task()
    TaskSession(task).save(status="waiting_confirmation", question="哪个字段？")
    # 新解释器从磁盘核对原问题。提交角色调用前的记录后直接退出，不运行清理代码。
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """import os, sys
from pathlib import Path
from unittest.mock import patch
from workbench.workflow.entry import get_development_task
from workbench.workflow import task_store
with patch.object(task_store, '_get_task_path', return_value=Path(sys.argv[1])):
    with task_store.open_task_store():
        task = get_development_task(sys.argv[2])
        assert task.state.status == 'waiting_confirmation'
        assert task.state.question == '哪个字段？' and task.state.repair_rounds == 0
        session = task_store.TaskSession(task)
        session.claim(task.revision, '城市')
        session.save(status='unconfirmed')
        os._exit(23)
""",
            str(task_path),
            task.request_id,
        ],
        check=False,
        timeout=30,
    )
    assert result.returncode == 23
    assert list_development_task_ids() == (task.request_id,)
    saved = get_development_task(task.request_id)
    assert saved and saved.state.status == "unconfirmed" and saved.state.repair_rounds == 0
    assert saved.clarifications[-1].content == "城市" and saved.revision == 3
    with pytest.raises(TaskConflictError):
        TaskSession(saved).claim(saved.revision, None)


def test_reject_duplicate_stale_and_damaged_snapshots(task_path: Path) -> None:
    task = _new_task()
    assert get_development_task(task.request_id) is None
    with pytest.raises(ValueError):
        get_development_task("../other")
    session = TaskSession(task)
    session.save(status="waiting_confirmation", question="哪个字段？")
    stale = TaskSession(session.task)
    with pytest.raises(TaskPersistenceError):
        TaskSession(task).save(status="ready")
    session.claim(1, "城市")
    with pytest.raises(TaskConflictError):
        stale.claim(1, "时间")
    assert get_development_task(task.request_id) == session.task
    with open_task_store() as db:
        db.execute("UPDATE tasks SET snapshot = json_remove(snapshot, '$.state')")
    with pytest.raises(ValueError, match="校验失败"):
        get_development_task(task.request_id)
    with pytest.raises(ValueError, match="校验失败"):
        read_task_snapshot(task.request_id)


def test_store_closes_after_last_user_and_recovers_after_failed_open(task_path: Path) -> None:
    task_path.write_bytes(b"damaged development database")
    with pytest.raises(sqlite3.DatabaseError):
        list_development_task_ids()
    task_path.unlink()
    with open_task_store() as first:
        with open_task_store() as second:
            assert first is second
        assert first.execute("SELECT COUNT(*) FROM tasks").fetchone() == (0,)
    with pytest.raises(sqlite3.ProgrammingError):
        first.execute("SELECT 1")
