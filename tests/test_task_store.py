"""只使用虚构开发请求、临时 SQLite 和本地 Python 进程。"""

import sqlite3
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from workbench.workflow.entry import (
    ChatRequest,
    DevelopmentTask,
    get_development_task,
    list_development_task_ids,
)
from workbench.workflow.intent.task_state import TaskPersistenceError
from workbench.workflow.task_store import TaskConflictError, TaskSession, open_task_store


@pytest.fixture
def task_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "development.sqlite3"
    monkeypatch.setattr("workbench.workflow.task_store._get_task_path", lambda: path)
    return path


def _new_task() -> DevelopmentTask:
    return DevelopmentTask(request_id=uuid4().hex, request=ChatRequest(text="调整演示接口"))


def test_restart_keeps_original_id_pause_and_repair_count(task_path: Path) -> None:
    task = _new_task()
    TaskSession(task).save(status="waiting_confirmation", question="哪个字段？", repair_rounds=2)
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
        assert task.state.question == '哪个字段？' and task.state.repair_rounds == 2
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
    assert saved and saved.state.status == "unconfirmed" and saved.state.repair_rounds == 2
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
