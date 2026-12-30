"""用隔离的旧表和当前回执验证 Pilot 监测。查询不调用宿主、模型、角色或 Git。"""

import json
import logging
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from workbench.monitor.backend import monitor_api
from workbench.monitor.backend.pilot_status import PilotStatus, read_pilot_status
from workbench.workflow import desktop_delivery, pilot_developer, pilot_review, task_store
from workbench.workflow.pilot_submissions import _create_planning
from workbench.workflow.pilot_tester import require_pilot_tester

_BASE = "http://127.0.0.1:8765"
_PATH = "/api/pilot/status"
_HEADERS = {"Origin": _BASE, "Sec-Fetch-Site": "same-origin"}
_TASK, _CALL, _TEST, _AUDIT, _OWNER = (char * 32 for char in "abcde")
_TREE = "f" * 40
_PRIVATE = "fixture-private"
_FAILED = json.dumps([{"check_id": _PRIVATE, "outcome": "failed"}])


@pytest.fixture
def database(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    path = tmp_path / "tasks.sqlite3"
    monkeypatch.setattr(task_store, "_get_task_path", lambda: path)
    monkeypatch.setattr(monitor_api, "get_llm_log_directory", lambda _settings: tmp_path)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    return path


@pytest.fixture
def records(database: Path) -> Iterator[sqlite3.Connection]:
    with task_store.open_task_store() as db:
        db.execute("CREATE TABLE pilot_submissions(task_id TEXT PRIMARY KEY,planning_status,owner)")
        db.execute(
            "INSERT INTO pilot_submissions VALUES (?,'decision_recorded',?)", (_TASK, _OWNER)
        )
        pilot_developer._create_runs(db)
        yield db


def test_status_api_is_local_read_only_and_handles_unavailable_storage(
    database: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="uvicorn.monitor")
    with TestClient(monitor_api.create_app(log_directory=tmp_path), base_url=_BASE) as isolated:
        assert isolated.get(_PATH, headers=_HEADERS).status_code == 503
    with TestClient(monitor_api.create_app(), base_url=_BASE) as client:
        assert client.get(_PATH).status_code == 403
        assert (
            client.get(_PATH, headers=_HEADERS | {"Origin": "https://other.test"}).status_code
            == 403
        )
        assert client.get(_PATH + "?q=" + _PRIVATE, headers=_HEADERS).status_code == 400
        assert client.post(_PATH, headers=_HEADERS, json={}).status_code == 405
        response = client.get(_PATH, headers=_HEADERS)
        assert response.status_code == 200 and response.json() == []
        assert response.headers["cache-control"] == "no-store"
        assert not database.exists()
        with task_store.lock_task_store():
            pass
        before = database.read_bytes()
        assert client.get(_PATH, headers=_HEADERS).json() == []
        assert database.read_bytes() == before
        database.write_bytes(_PRIVATE.encode() * 64)
        failed = client.get(_PATH, headers=_HEADERS)
        assert failed.status_code == 503
    assert _PRIVATE not in failed.text + caplog.text
    assert "route=/api/pilot/status | status=503" in caplog.text
    assert any(record.levelno == logging.ERROR for record in caplog.records)


def test_planning_and_bad_rows_stay_isolated(
    records: sqlite3.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    db = records
    _create_planning(db)
    db.execute("INSERT INTO pilot_planning VALUES (?,'plan',?, 'reviewing',NULL)", (_TASK, b"x"))
    db.executemany(
        "INSERT INTO pilot_submissions VALUES (?,'decision_recorded',?)",
        [(key, _OWNER) for key in (_CALL, _TEST, _AUDIT, _PRIVATE)],
    )
    db.execute("INSERT INTO pilot_planning VALUES (?,'plan',?,'stop',?)", (_CALL, b"x", b"y"))
    db.execute("INSERT INTO pilot_developer_runs(task_id,state) VALUES (?,'approved')", (_TEST,))
    db.execute(
        "INSERT INTO pilot_developer_runs(task_id,state,call_id) VALUES (?,'ready',?)",
        (_AUDIT, _PRIVATE),
    )
    before = db.total_changes
    with TestClient(monitor_api.create_app(), base_url=_BASE) as client:
        response = client.get(_PATH, headers=_HEADERS)
    assert response.status_code == 200
    items = {item["request_id"]: PilotStatus.model_validate(item) for item in response.json()}
    assert set(items) == {_TASK, _CALL, _TEST, _AUDIT}
    assert items[_TASK].stage == "review" and items[_TASK].state == "unknown"
    assert items[_CALL].state == "blocked" and "停止" in items[_CALL].label
    assert "未记录开发接手" in items[_TEST].label
    assert items[_AUDIT].state == "unknown" and "待核实" in items[_AUDIT].label
    assert db.total_changes == before and not db.in_transaction
    assert "count=2" in caplog.text
    assert _PRIVATE not in response.text + caplog.text
    assert _OWNER not in response.text


def _status() -> PilotStatus:
    (item,) = read_pilot_status()
    assert _PRIVATE not in item.model_dump_json()
    return item


def test_legacy_direct_delivery_needs_matching_desktop_receipt(records: sqlite3.Connection) -> None:
    db = records
    db.execute("INSERT INTO pilot_developer_runs(task_id,state) VALUES (?,'direct')", (_TASK,))
    desktop_delivery._create_desktop_tasks(db)
    now = datetime.now(UTC)
    db.execute(
        "INSERT INTO desktop_tasks VALUES (?,?,?,'started',?,NULL,NULL)",
        (_TASK, _OWNER, _PRIVATE, now.isoformat()),
    )
    assert "桌面已开工" in _status().label and _status().state == "unknown"
    db.execute("UPDATE pilot_developer_runs SET state='completed'")
    db.execute(
        "UPDATE desktop_tasks SET status='completed',finished_at=?,commit_id=?",
        (now.isoformat(), _TREE),
    )
    assert _status().state == "unknown"
    receipt = desktop_delivery.DesktopDelivery(
        commit_id=_TREE, summary=_PRIVATE, recorded_at=now, python_tests=1, review_passed=True
    )
    desktop_delivery._record_delivery(db, receipt)
    assert _status().state == "success"
    db.execute("UPDATE desktop_tasks SET owner=?", (_CALL,))
    assert _status().state == "unknown"
    db.execute("UPDATE desktop_tasks SET owner=?", (_OWNER,))
    db.execute("UPDATE desktop_deliveries SET digest=?", (b"bad",))
    assert _status().state == "unknown"


def _submit(db: sqlite3.Connection, *, previous: int = 0) -> None:
    db.execute(
        "INSERT INTO pilot_developer_runs(task_id,state,call_id) VALUES (?,'ready',?)",
        (_TASK, _CALL),
    )
    db.execute("CREATE TABLE pilot_codex_candidates(task_id,call_id,tree,returned,preflight)")
    db.executemany(
        "INSERT INTO pilot_codex_candidates VALUES (?,?,?,?,NULL)",
        [(_TASK, f"{n:032x}", f"{n:040x}", _PRIVATE) for n in range(previous)],
    )
    db.execute("INSERT INTO pilot_codex_candidates VALUES (?,?,?,NULL,NULL)", (_TASK, _CALL, _TREE))
    require_pilot_tester(db, pilot_developer.PilotDeveloperRun(task_id=_TASK, call_id=_CALL))


def _set_test(db: sqlite3.Connection, status: str, results: str | None = None) -> None:
    db.execute(
        "UPDATE pilot_tester_runs SET state=?,call_id=?,candidate_tree=?,check_ids=?,results=?",
        (status, _TEST, _TREE, json.dumps([_PRIVATE]), results),
    )


def test_only_delivery_is_success_and_query_preserves_outer_transaction(
    records: sqlite3.Connection,
) -> None:
    db = records
    db.execute("BEGIN")
    _submit(db)
    assert "待独测预检" in _status().label
    db.execute("UPDATE pilot_codex_candidates SET preflight=?", (_FAILED,))
    item = _status()
    assert item.state == "failed" and "修订" in item.label and item.automatic_repairs == 0
    db.execute("UPDATE pilot_codex_candidates SET preflight=NULL")
    _set_test(db, "started")
    item = _status()
    assert item.stage == "tester" and item.state == "unknown" and "独测" in item.label
    _set_test(db, "passed", json.dumps([{"check_id": _PRIVATE, "outcome": "passed"}]))
    assert "待只读审查" in _status().label and _status().state == "unknown"
    pilot_review._ensure_review_history(db)
    db.execute(
        "INSERT INTO pilot_audit_history(task_id, developer_call_id, test_call_id, call_id, "
        "candidate_tree, state) VALUES (?,?,?,?,?,'started')",
        (_TASK, _CALL, _TEST, _AUDIT, _TREE),
    )
    assert _status().state == "unknown" and "审查结果" in _status().label
    db.execute("UPDATE pilot_audit_history SET state='blocked', block_reason='output_truncated'")
    item = _status()
    assert item.state == "blocked" and item.recovery and "预算" in item.recovery
    db.execute("UPDATE pilot_audit_history SET state='passed', block_reason=NULL")
    assert _status().state == "unknown" and "待交付" in _status().label
    db.execute("UPDATE pilot_developer_runs SET state='completed'")
    assert _status().state == "unknown"
    db.execute("UPDATE pilot_developer_runs SET commit_id=?", ("a" * 40,))
    assert _status().state == "success" and _status().stage == "codex"
    assert db.in_transaction
    db.rollback()
    assert _status().state == "unknown"


def test_manual_approval_counts_returns_even_after_release(records: sqlite3.Connection) -> None:
    db = records
    _submit(db, previous=3)
    _set_test(db, "failed", _FAILED)
    waiting = _status()
    assert waiting.state == "blocked" and "待人工批准" in waiting.label
    assert (waiting.automatic_repairs, waiting.manual_repairs) == (3, 0)
    db.execute("CREATE TABLE pilot_manual_repairs(task_id,call_id,receipt)")
    db.execute("INSERT INTO pilot_manual_repairs VALUES (?,?,?)", (_TASK, _CALL, _PRIVATE))
    db.execute("UPDATE pilot_codex_candidates SET returned=? WHERE call_id=?", (_PRIVATE, _CALL))
    revising = _status()
    assert "修订" in revising.label and revising.recovery and "新候选" in revising.recovery
    assert (revising.automatic_repairs, revising.manual_repairs) == (3, 1)
    db.execute("UPDATE pilot_developer_runs SET state='interrupted'")
    stopped = _status()
    assert stopped.state == "failed" and "中断" in stopped.label
    assert (stopped.automatic_repairs, stopped.manual_repairs) == (3, 1)
    assert stopped.unclassified_repairs == 0


def test_legacy_excess_returns_are_unclassified(records: sqlite3.Connection) -> None:
    db = records
    _submit(db, previous=13)
    db.execute("CREATE TABLE pilot_manual_repairs(task_id,call_id,receipt)")
    db.executemany(
        "INSERT INTO pilot_manual_repairs VALUES (?,?,?)",
        [(_TASK, f"{n:032x}", _PRIVATE) for n in (11, 12)],
    )
    item = _status()
    assert (item.automatic_repairs, item.manual_repairs, item.unclassified_repairs) == (3, 2, 8)


def test_native_repair_stopped_and_unclaimed_rounds_do_not_count(
    records: sqlite3.Connection,
) -> None:
    db = records
    db.execute(
        "INSERT INTO pilot_developer_runs(task_id,state,call_id) VALUES (?,'ready',?)",
        (_TASK, _CALL),
    )
    require_pilot_tester(db, pilot_developer.PilotDeveloperRun(task_id=_TASK, call_id=_CALL))
    _set_test(db, "failed", _FAILED)
    db.execute(
        "CREATE TABLE pilot_repair_runs(task_id,developer_call_id,test_call_id,candidate_tree,"
        "state,round_number)"
    )
    db.execute("INSERT INTO pilot_repair_runs VALUES (?,NULL,NULL,NULL,'claimed',1)", (_TASK,))
    db.execute(
        "INSERT INTO pilot_repair_runs VALUES (?,?,?,?,'stopped',2)",
        (_TASK, _CALL, _TEST, _TREE),
    )
    item = _status()
    assert item.stage == "developer" and item.state == "blocked"
    assert "停止" in item.label and item.recovery is None
    assert (item.automatic_repairs, item.manual_repairs, item.unclassified_repairs) == (1, 0, 0)


def test_unrecognized_preflight_reason_does_not_leak_or_suggest_retry(
    records: sqlite3.Connection,
) -> None:
    db = records
    _submit(db)
    db.execute(
        "CREATE TABLE pilot_preflight(task_id,developer_call_id,candidate_tree,manifest,"
        "budget,reason,bound)"
    )
    db.execute(
        "INSERT INTO pilot_preflight VALUES (?,?,?,?,?,?,0)",
        (_TASK, _CALL, _TREE, bytes(32), bytes(32), _PRIVATE),
    )
    item = _status()
    assert item.state == "blocked" and item.recovery and "不要重复派发" in item.recovery
    db.execute("UPDATE pilot_preflight SET reason='stream.tool'")
    item = _status()
    assert item.recovery and "断流" in item.recovery and "工具异常" in item.recovery


def test_mixed_results_keep_all_blockers_without_direct_retry(records: sqlite3.Connection) -> None:
    db = records
    _submit(db)
    results = [
        *json.loads(_FAILED),
        {"check_id": "other", "outcome": "unverified", "reason": "timeout", "timeout_seconds": 30},
    ]
    _set_test(db, "failed", json.dumps(results))
    db.execute("UPDATE pilot_tester_runs SET check_ids=?", (json.dumps([_PRIVATE, "other"]),))
    item = _status()
    assert item.state == "blocked" and item.recovery
    assert all(text in item.recovery for text in ("超时", "已确认失败", "不可直接续测"))
