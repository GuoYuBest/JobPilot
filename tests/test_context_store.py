"""开发上下文存储仅使用虚构消息、临时任务库和本地进程内接口。"""

import json
import logging
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend.config import DevelopmentLogSettings
from workbench.agents import Role
from workbench.context.context_store import (
    ContextMessage,
    ContextStore,
    ContextSummary,
    ContextUsage,
    get_context_session_id,
)
from workbench.logger import configure_llm_logging, log_event, request_context, shutdown_llm_logging
from workbench.monitor.backend.monitor_api import create_app
from workbench.workflow.entry import ChatRequest, DevelopmentTask, get_development_task
from workbench.workflow.intent.task_state import TaskPersistenceError
from workbench.workflow.task_store import TaskConflictError, TaskSession, open_task_store


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ContextStore:
    monkeypatch.setattr(
        "workbench.workflow.task_store._get_task_path", lambda: tmp_path / "tasks.db"
    )
    return ContextStore(session_id="demo-session")


def _message() -> ContextMessage:
    return ContextMessage(request_id=uuid4().hex, role="user", content="  private-原文\n")


def _summary(version: int = 1, parent: ContextSummary | None = None) -> ContextSummary:
    return ContextSummary(
        request_id=uuid4().hex,
        content="private-摘要",
        version=version,
        model="demo-model",
        tokens_before=32100,
        tokens_after=19900,
        parent_summary_id=parent.summary_id if parent else None,
    )


def _usage() -> ContextUsage:
    return ContextUsage(
        request_id=uuid4().hex, call_id=uuid4().hex, role="classifier", phase="intent"
    )


def test_reopen_legacy_task_and_trace_repeated_compression(store: ContextStore) -> None:
    original = _message()
    session = TaskSession(
        DevelopmentTask(request_id=original.request_id, request=ChatRequest(text="演示请求"))
    )
    session.save(status="waiting_confirmation", question="哪个字段？", repair_rounds=2)
    with open_task_store() as db:
        assert db.execute("PRAGMA user_version").fetchone() == (0,)
        assert not db.execute(
            "SELECT name FROM sqlite_schema WHERE name LIKE 'context_%'"
        ).fetchall()
        reply = ContextMessage(
            request_id=original.request_id, role="assistant", content="答复" * 2500
        )
        store.save_messages([original, reply])
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM context_messages").fetchone() == (2,)
        first = _summary()
        store.save_summary(first, message_ids=[original.message_id])
        assert store.usages_for_summary(first.summary_id) == ()
        second = _summary(2, first)
        store.save_summary(second, message_ids=[reply.message_id])
        third = _summary(3, second)
        store.save_summary(third)
        independent = _summary(4)
        store.save_summary(independent, message_ids=[reply.message_id])
    with pytest.raises(sqlite3.ProgrammingError):
        db.execute("SELECT 1")

    reopened = ContextStore(session_id=store.session_id)
    assert reopened.list_messages() == (original, reply)
    assert reopened.get_summary() == independent
    assert reopened.get_summary(third.summary_id) == third
    assert reopened.messages_for_summary(third.summary_id) == (original, reply)
    assert reopened.messages_for_summary(third.summary_id, include_parents=False) == ()
    assert reopened.messages_for_summary(second.summary_id, include_parents=False) == (reply,)
    assert reopened.messages_for_summary(independent.summary_id) == (reply,)
    assert reopened.summaries_for_message(original.message_id) == (first, second, third)
    assert reopened.summaries_for_message(reply.message_id) == (second, third, independent)
    assert get_context_session_id(original.request_id) == store.session_id
    assert get_context_session_id(third.request_id) == store.session_id
    assert get_development_task(original.request_id) == session.task
    session.claim(session.task.revision, "城市")
    assert session.task.revision == 2 and session.state.repair_rounds == 2


def test_usage_is_explicit_many_to_many_and_scoped_to_exact_call(store: ContextStore) -> None:
    message, first = _message(), _summary()
    second = _summary(2, first)
    store.save_messages([message])
    store.save_summary(first, message_ids=[message.message_id])
    store.save_summary(second)
    classifier = _usage()
    assert store.summaries_for_call(classifier.call_id) == ()
    assert store.usages_for_summary(first.summary_id) == ()
    store.record_usage(classifier, summary_ids=[second.summary_id])
    assert store.usages_for_summary(first.summary_id) == ()
    role = ContextUsage(
        request_id=classifier.request_id,
        call_id=uuid4().hex,
        role=Role.BACKEND_DEVELOPER,
        phase="task",
    )
    another = role.model_copy(update={"call_id": uuid4().hex})
    store.record_usage(role, summary_ids=[first.summary_id, second.summary_id])
    store.record_usage(another, summary_ids=[first.summary_id])
    with pytest.raises(TaskConflictError):
        store.record_usage(another, summary_ids=[second.summary_id])
    assert store.usages_for_request(classifier.request_id) == (classifier, role, another)
    assert store.summaries_for_call(classifier.call_id) == (second,)
    assert store.summaries_for_call(role.call_id) == (first, second)
    assert store.usages_for_summary(first.summary_id) == (role, another)
    assert store.usages_for_summary(second.summary_id) == (classifier, role)


def test_reject_cross_session_links_and_workspace_reuse(
    store: ContextStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, message, usage = _summary(), _message(), _usage()
    store.save_messages([message])
    store.save_summary(first, message_ids=[message.message_id])
    store.record_usage(usage, summary_ids=[first.summary_id])
    other = ContextStore(session_id="another")
    assert other.list_messages() == other.messages_for_summary(first.summary_id) == ()
    assert other.get_summary(first.summary_id) is None
    assert other.summaries_for_message(message.message_id) == ()
    assert other.summaries_for_call(usage.call_id) == ()
    assert other.usages_for_summary(first.summary_id) == ()
    assert other.usages_for_request(usage.request_id) == ()
    same_text = _message()
    other.save_messages([same_text])
    with pytest.raises(TaskConflictError):
        other.save_messages([_message().model_copy(update={"request_id": message.request_id})])
    with pytest.raises(TaskConflictError):
        other.save_summary(_summary(), message_ids=[same_text.message_id, message.message_id])
    with pytest.raises(TaskConflictError):
        other.save_summary(_summary(parent=first))
    with pytest.raises(TaskConflictError):
        other.record_usage(_usage(), summary_ids=[first.summary_id])
    assert other.list_messages() == (same_text,) and other.get_summary() is None
    monkeypatch.setattr(
        "workbench.workflow.task_store._get_task_path", lambda: tmp_path / "other.db"
    )
    assert store.list_messages() == () and store.get_summary() is None
    assert get_context_session_id(message.request_id) is None
    assert store.summaries_for_call(usage.call_id) == ()


def test_concurrent_versions_and_duplicate_messages_roll_back(store: ContextStore) -> None:
    message = _message()
    store.save_messages([message])
    with pytest.raises(TaskConflictError):
        store.save_messages([_message(), message])
    assert store.list_messages() == (message,)

    def save(summary: ContextSummary) -> ContextSummary | None:
        try:
            store.save_summary(summary, message_ids=[message.message_id])
        except TaskConflictError:
            return None
        return summary

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(save, [_summary() for _ in range(4)]))
    assert results.count(None) == 3
    assert store.summaries_for_message(message.message_id) == tuple(s for s in results if s)
    assert save(_summary(3)) is None


def test_process_exit_during_source_insert_keeps_last_version(
    store: ContextStore, tmp_path: Path
) -> None:
    message, first = _message(), _summary()
    store.save_messages([message])
    store.save_summary(first, message_ids=[message.message_id])
    # 新进程回查第一版，故意在第二版正文已写、来源尚未写完时退出。
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """import os, sys
from pathlib import Path
from unittest.mock import patch
from workbench.workflow import task_store
from workbench.context.context_store import ContextStore
with patch.object(task_store, '_get_task_path', return_value=Path(sys.argv[1])):
    store = ContextStore(session_id=sys.argv[2])
    first = store.get_summary()
    assert first.version == 1
    (message,) = store.messages_for_summary(first.summary_id)
    with task_store.open_task_store() as db:
        db.create_function("stop_process", 0, lambda: os._exit(23))
        db.execute('''CREATE TEMP TRIGGER interrupt BEFORE INSERT ON context_sources
                      BEGIN SELECT stop_process(); END''')
        second = first.model_copy(update={
            "version": 2, "summary_id": "next", "parent_summary_id": first.summary_id
        })
        store.save_summary(second, message_ids=[message.message_id])
""",
            str(tmp_path / "tasks.db"),
            store.session_id,
        ],
        check=False,
        timeout=30,
    )
    assert result.returncode == 23
    assert store.get_summary() == first
    assert store.get_summary("next") is None
    assert store.summaries_for_message(message.message_id) == (first,)


def test_interrupted_writes_leave_no_partial_record_or_usage(
    store: ContextStore, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    message, first = _message(), _summary()
    store.save_messages([message])
    store.save_summary(first, message_ids=[message.message_id])
    second, usage = _summary(2, first), _usage()
    with open_task_store() as db:
        db.execute(
            """CREATE TRIGGER stop_sources BEFORE INSERT ON context_sources
               BEGIN SELECT RAISE(ABORT, 'private-write-error'); END"""
        )
        configure_llm_logging(DevelopmentLogSettings(directory=tmp_path))
        try:
            with (
                request_context(second.request_id),
                pytest.raises(TaskPersistenceError, match="核实") as error,
            ):
                try:
                    store.save_summary(second, message_ids=[message.message_id])
                except TaskPersistenceError:
                    # 模拟开发入口处理边界，仅用项目日志器输出脱敏异常。
                    log_event(
                        "request.failed", "开发任务状态保存失败", level=logging.ERROR, exc_info=True
                    )
                    raise
        finally:
            shutdown_llm_logging()
        assert "private-" not in str(error.value)
        log = (tmp_path / "llm.jsonl").read_text(encoding="utf-8")
        event = json.loads(log)
        assert event["level"] == "ERROR" and event["request_id"] == second.request_id
        assert event["error_type"] == "TaskPersistenceError" and event["stack"]
        assert "private-" not in log + capsys.readouterr().err
        assert store.get_summary() == first
        assert get_context_session_id(second.request_id) is None
        db.execute(
            """CREATE TRIGGER ignore_usage BEFORE INSERT ON context_usages
               BEGIN SELECT RAISE(IGNORE); END"""
        )
        with pytest.raises(TaskPersistenceError, match="不完整"):
            store.record_usage(usage, summary_ids=[first.summary_id])
        assert not db.in_transaction
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    assert store.usages_for_request(usage.request_id) == ()
    assert store.usages_for_summary(first.summary_id) == ()
    assert get_context_session_id(usage.request_id) is None
    assert store.messages_for_summary(first.summary_id) == (message,)


def test_invalid_records_are_rejected_before_writing(store: ContextStore) -> None:
    with pytest.raises(ValueError):
        ContextStore(session_id="")
    with pytest.raises(ValueError):
        store.save_messages([])
    for changes in ({"role": "system"}, {"content": "  "}, {"request_id": "short"}):
        with pytest.raises(ValueError):
            store.save_messages([_message().model_copy(update=changes)])
    for change in ({"version": True}, {"tokens_after": 0}, {"model": " "}, {"content": ""}):
        with pytest.raises(ValueError):
            store.save_summary(_summary().model_copy(update=change), message_ids=["demo"])
    with pytest.raises(ValueError):
        store.save_summary(_summary())
    with pytest.raises(ValueError):
        store.save_summary(_summary(), message_ids=["same", "same"])
    with pytest.raises(ValueError):
        store.record_usage(_usage(), summary_ids=[])
    with pytest.raises(ValueError):
        store.get_summary(" ")
    assert not store.list_messages() and not store.get_summary()


def test_unsupported_store_version_is_preserved(store: ContextStore) -> None:
    with open_task_store() as db:
        db.execute("PRAGMA user_version = 99")
        with pytest.raises(TaskPersistenceError, match="版本"):
            store.save_messages([_message()])
        assert db.execute("PRAGMA user_version").fetchone() == (99,)


def test_private_context_is_not_in_task_snapshot_or_monitor(
    store: ContextStore, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    message = _message()
    session = TaskSession(
        DevelopmentTask(request_id=message.request_id, request=ChatRequest(text="演示请求"))
    )
    session.save(status="waiting_confirmation", question="哪个字段？")
    summary = _summary().model_copy(update={"request_id": message.request_id})
    store.save_messages([message])
    store.save_summary(summary, message_ids=[message.message_id])
    assert "private-" not in repr((message, summary))
    assert "private-" not in session.task.model_dump_json()
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1:8765") as client:
        response = client.get(
            f"/api/tasks/{message.request_id}", headers={"Sec-Fetch-Site": "same-origin"}
        )
        assert response.status_code == 200
        assert "private-" not in response.text
        assert store.session_id not in response.text
    assert "private-" not in caplog.text
