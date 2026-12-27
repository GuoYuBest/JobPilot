"""使用隔离回执、模拟开发日志核对检索观察统计，不接触真实模型或工作区。"""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from time import time
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from test_candidate_api import _HEADERS, _ORIGIN
from test_candidate_api import client as client
from test_candidate_review import path as path
from test_capture_workflow import cli_fixture as cli_fixture
from test_capture_workflow import samples as samples
from test_knowledge import model as model

from workbench.capture import session
from workbench.evaluation.evaluation import RequestScore
from workbench.knowledge import sources, usage
from workbench.monitor.backend import rag_effects
from workbench.monitor.backend.monitor_api import create_app
from workbench.workflow.entry import ChatRequest
from workbench.workflow.intent.task_state import TaskState
from workbench.workflow.task_store import DevelopmentTask

_URL = "/api/rag/effects"


def test_archived_task_keeps_first_developer_group_with_late_hit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request_id, first, second = "a" * 32, "b" * 32, "c" * 32
    now = time()
    score = RequestScore(
        request_id=request_id,
        started=datetime.fromtimestamp(now - 10, UTC),
        intent="execution",
        outcome="blocked",
    )
    task = DevelopmentTask(
        request_id=request_id,
        request=ChatRequest(text="旧任务"),
        state=TaskState(status="blocked", dispatch_runs=()),
    )
    monkeypatch.setattr(
        rag_effects, "read_task_snapshot", lambda key: task if key == request_id else None
    )

    def observation(owner: str, provided: bool) -> rag_effects._Observation:
        return rag_effects._Observation(
            owner=owner,
            created=now - 5,
            versions={"d" * 32: "e" * 64},
            provided=int(provided),
            result="completed",
            selected=None,
            vote=None,
            latency_ms=None,
        )

    trace = rag_effects._Trace(developers=[first, second], finished=now - 1)
    receipts = {first: observation(first, False), second: observation(second, True)}
    historical = rag_effects._task(score, trace, receipts, now, {first: [observation(first, True)]})
    assert historical and not historical.provided and historical.linked == 3
    assert rag_effects._task(score, trace, {second: receipts[second]}, now, {}) is None


def test_scope_and_missing_storage(client: TestClient, path: Path) -> None:
    assert client.get(_URL).status_code == 403
    client.headers.update(_HEADERS)
    assert client.get(_URL + "?days=7").status_code == 400
    assert client.get(_URL, headers={"Origin": "https://example.org"}).status_code == 403
    assert client.post(_URL).status_code == 415
    assert client.post(_URL, json={}).status_code == 405
    with patch("workbench.knowledge.search.read") as lookup:
        response = client.get(_URL)
        lookup.assert_not_called()
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    summary = response.json()["windows"][0]
    assert summary["total"]["queries"] == 0 and summary["total"]["hit_rate"] is None
    assert summary["all"]["recurrence"] == {"value": None, "n": 0}
    assert not usage.home(create=False).exists()
    with TestClient(create_app(path.parent), base_url=_ORIGIN, headers=_HEADERS) as isolated:
        assert isolated.get(_URL).status_code == 503
    (usage.home() / "usage.sqlite3").write_bytes(b"private")
    failure = client.get(_URL)
    assert failure.status_code == 503 and "private" not in failure.text


def test_legacy_feedback_windows_and_read_only_refresh(client: TestClient, path: Path) -> None:
    guide = sources._guides()[0][0]
    owner = session.alias("desktop-private")
    db_path = usage.home() / "usage.sqlite3"
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("""CREATE TABLE usage(id TEXT PRIMARY KEY,owner TEXT NOT NULL,
             created REAL NOT NULL,versions TEXT NOT NULL,provided INTEGER NOT NULL,
             result TEXT,selected TEXT,vote TEXT)""")
        for n, age in enumerate((9, 40)):
            db.execute(
                "INSERT INTO usage VALUES(?,?,?,?,1,NULL,?,?)",
                (
                    str(n) * 32,
                    owner,
                    time() - age * 86400,
                    json.dumps({guide.id: guide.version}),
                    guide.version,
                    "helpful",
                ),
            )
    before = db_path.read_bytes()
    client.headers.update(_HEADERS)
    legacy = client.get(_URL).json()["windows"][0]["desktop"]
    assert legacy["adoption_rate"] == 1 and legacy["queries"] == 1 and legacy["latency_ms"] is None
    assert db_path.read_bytes() == before
    ignored = usage.record(owner, [guide], provided=True, latency_ms=3)
    usage.respond(owner, ignored, None, "unused")
    used = usage.record(owner, [guide], provided=True, latency_ms=0)
    usage.respond(owner, used, guide, "unhelpful")
    usage.record(owner, [guide], provided=True)
    usage.record(owner, [], provided=False, latency_ms=6)
    usage.record(session.alias("separate"), [guide], provided=False, result="completed")
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute(
            "INSERT INTO usage(id,owner,created,versions,provided) VALUES(?,?,?,'private',0)",
            ("bad", owner, time()),
        )
    before = db_path.read_bytes()
    first = client.get(_URL)
    body = first.json()
    assert body["invalid"] == 1 and "private" not in first.text and owner not in first.text
    assert guide.id not in first.text and guide.version not in first.text
    full, week = body["windows"]
    assert full["desktop"]["feedback"] == 3 and full["desktop"]["adoption_rate"] == 2 / 3
    assert full["desktop"]["helpful"] == full["desktop"]["unhelpful"] == 1
    assert full["desktop"]["latency_ms"] == 3 and full["desktop"]["timed"] == 3
    assert week["desktop"]["queries"] == 4 and week["desktop"]["adoption_rate"] == 0.5
    assert full["total"]["hit_rate"] == 5 / 6
    assert full["workbench"]["matched"] == 1 and full["workbench"]["provided"] == 0
    assert full["unlinked"] == 1 and not full["all"]["tasks"]
    assert client.get(_URL).json()["windows"] == body["windows"]
    assert db_path.read_bytes() == before
    with patch("workbench.monitor.backend.rag_effects.iter_history", side_effect=OSError):
        partial = client.get(_URL).json()
        assert partial["history_unavailable"] and partial["windows"][0]["total"] == full["total"]
