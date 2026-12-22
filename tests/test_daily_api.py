"""用虚构快照和监测事件核对只读日常开发视图。"""

import hashlib
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from test_development import (
    _AUDIT,
    _BACKEND_TASK,
    _DOCUMENT,
    _PASSED,
    _completed,
    _decision,
    _development_plan,
)
from test_evaluation import _event

from workbench.agents import Role
from workbench.agents.role_agents import RolePhase
from workbench.monitor.backend.daily_api import DAILY_ACTIVITY_TYPE
from workbench.monitor.backend.monitor_api import create_app
from workbench.monitor.backend.monitor_events import MonitorEvent
from workbench.monitor.backend.task_api import recent_task_call
from workbench.tools.execution_evidence import VerificationEvidence
from workbench.workflow.chat_request import ChatRequest
from workbench.workflow.delivery import DeliveryReceipt
from workbench.workflow.desktop_delivery import (
    DesktopDelivery,
    DesktopRegistration,
    DesktopTask,
    DesktopTaskStart,
    record_desktop_delivery,
    start_desktop_task,
)
from workbench.workflow.intent.dispatch import DispatchRun
from workbench.workflow.intent.execution_report import ExecutionReport
from workbench.workflow.intent.intent_recognition import IntentDecision
from workbench.workflow.intent.task_state import TaskState
from workbench.workflow.intent.work_plan import (
    IndependentTestReport,
    RequirementAnalysis,
    TaskBreakdown,
)
from workbench.workflow.task_store import (
    DevelopmentTask,
    lock_task_store,
    open_task_store,
    read_task_snapshots,
)

_ORIGIN = "http://127.0.0.1:8765"
_HEADERS = {"sec-fetch-site": "same-origin"}
_PATH = "/api/daily"


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr("workbench.workflow.task_store._get_task_path", lambda: tmp_path / "db")
    monkeypatch.setattr(
        "workbench.monitor.backend.monitor_api.get_llm_log_directory", lambda _: tmp_path
    )
    with TestClient(create_app(), base_url=_ORIGIN, headers=_HEADERS) as monitor:
        yield monitor


def _insert(state: TaskState, *, evaluation: bool = False, confirmed: bool = False) -> str:
    task = DevelopmentTask(
        request_id=uuid4().hex,
        revision=2,
        request=ChatRequest(text="private-original"),
        is_evaluation=evaluation,
        state=state,
        delivery=DeliveryReceipt(revision=1, commit_id="a" * 40, checked_ids=(1, 2))
        if confirmed
        else None,
    )
    payload = task.model_dump_json()
    with lock_task_store() as db:
        db.execute(
            "INSERT INTO tasks VALUES (?,?,?,?)",
            (task.request_id, 2, payload, hashlib.sha256(payload.encode()).digest()),
        )
    return task.request_id


def _stopped(role: Role = Role.FRONTEND_DEVELOPER, summary: str = "") -> TaskState:
    decision = IntentDecision.model_validate_json(_decision("execution", role))
    decision.summary = summary
    return TaskState(
        status="unconfirmed", stop_reason="invalid_receipt", decision=decision, dispatch_runs=()
    )


def test_read_scope_no_side_effects(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert client.get(_PATH).json() == {"items": [], "skipped": 0, "log_incomplete": False}
    assert not (tmp_path / "db").exists()
    assert client.get(_PATH, headers={"accept": DAILY_ACTIVITY_TYPE}).json() == {
        "activity": [],
        "skipped": 0,
        "log_incomplete": False,
    }
    assert not (tmp_path / "db").exists()
    assert client.get(_PATH, headers={"sec-fetch-site": "none"}).status_code == 403
    assert client.get(_PATH, headers={"origin": "https://example.org"}).status_code == 403
    assert client.get(_PATH + "?limit=1").status_code == 400
    assert client.post(_PATH, headers={"origin": _ORIGIN}, json={}).status_code == 405
    (tmp_path / "db").write_bytes(b"private-not-a-db")
    response = client.get(_PATH)
    assert response.status_code == 503 and "private" not in response.text
    deny = Mock(side_effect=AssertionError("独立日志服务不能读取任务"))
    monkeypatch.setattr("workbench.monitor.backend.monitor_api.read_daily", deny)
    with TestClient(create_app(tmp_path), base_url=_ORIGIN, headers=_HEADERS) as isolated:
        assert isolated.get(_PATH).status_code == 503
    deny.assert_not_called()


def test_daily_activity_keeps_same_id_separate_and_usage_unknown(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request_id = _insert(_stopped(summary="工作台任务"))
    _insert(_stopped(), evaluation=True)
    desktop = DesktopTask(
        task_id=request_id,
        summary="桌面任务",
        status="started",
        started_at=datetime.now(UTC),
        finished_at=None,
        elapsed_ms=None,
        delivery=None,
    )
    monkeypatch.setattr(
        "workbench.monitor.backend.daily_api.read_desktop_activity", lambda: ([], [desktop], 0)
    )
    before = (tmp_path / "db").read_bytes()
    response = client.get(_PATH, headers={"accept": DAILY_ACTIVITY_TYPE})
    assert response.status_code == 200 and response.headers["vary"] == "Accept"
    rows = response.json()["activity"]
    assert [(row["source"], row["id"], row["status"]) for row in rows] == [
        ("desktop", request_id, "desktop-started"),
        ("workbench", request_id, "unconfirmed"),
    ]
    assert all(row["usage"] is None and row["commit_id"] is None for row in rows)
    assert rows[0]["record"]["task_id"] == rows[1]["record"]["request_id"] == request_id
    assert (tmp_path / "db").read_bytes() == before


def test_history_filter_privacy_and_bad_rows(client: TestClient, tmp_path: Path) -> None:
    first = _insert(_stopped())
    _insert(_stopped(), evaluation=True)
    _insert(_stopped(Role.TEST_ENGINEER))
    _insert(TaskState(dispatch_runs=()))
    unmatched = _stopped()
    assert unmatched.decision
    unmatched.decision.targets[0].capability = "unknown"
    _insert(unmatched)
    with lock_task_store() as db:
        db.execute("INSERT INTO tasks VALUES (?, 1, 'private', X'00')", (uuid4().hex,))
        db.execute("INSERT INTO tasks VALUES (?, 1, CAST(X'80' AS TEXT), X'00')", (uuid4().hex,))
        legacy = json.loads(
            db.execute("SELECT snapshot FROM tasks WHERE request_id=?", (first,)).fetchone()[0]
        )
        legacy.pop("schema_version")
        legacy["state"].pop("dispatch_runs")
        legacy["request_id"] = uuid4().hex
        payload = json.dumps(legacy)
        db.execute(
            "INSERT INTO tasks VALUES (?, 2, ?, ?)",
            (legacy["request_id"], payload, hashlib.sha256(payload.encode()).digest()),
        )
    with open_task_store():
        last = _insert(_stopped(Role.BACKEND_DEVELOPER, "🌲" * 241))
        before = (tmp_path / "db").read_bytes()
        response = client.get(_PATH)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert (tmp_path / "db").read_bytes() == before
    report = response.json()
    assert report["skipped"] == 3 and report["log_incomplete"]
    assert report["legacy_missing_dispatch"] == 1
    assert list(read_task_snapshots()).count(None) == 3
    newest, oldest = report["items"]
    assert newest["request_id"] == last and newest["summary"] == "🌲" * 240
    assert oldest == {
        "request_id": first,
        "summary": None,
        "status": "unconfirmed",
        "phase": "document",
        "revision": 2,
        "repair_rounds": 0,
        "evidence": "plan",
        "commit_id": None,
        "usage": None,
    }
    assert "private" not in response.text


def test_delivery_requires_receipt(client: TestClient) -> None:
    state = TaskState.model_validate_json(
        json.dumps(
            {
                "status": "completed",
                "decision": json.loads(_decision("execution", Role.BACKEND_DEVELOPER)),
                "document": RequirementAnalysis.model_validate_json(json.dumps(_DOCUMENT))
                .to_document()
                .model_dump(),
                "breakdown": json.loads(_development_plan(_BACKEND_TASK)),
                "dispatch_runs": [],
                "reports": [json.loads(_completed("private-report")), json.loads(_PASSED)],
                "review": json.loads(_AUDIT),
            }
        )
    )
    _insert(state)
    request_id = _insert(state, confirmed=True)
    response = client.get(_PATH)
    confirmed, pending = response.json()["items"]
    assert confirmed["phase"] == "delivery" and confirmed["evidence"] == "confirmed"
    assert confirmed["commit_id"] == "a" * 40
    assert pending["evidence"] == "pending" and pending["commit_id"] is None
    assert "private" not in response.text
    detail = client.get(f"{_PATH}/{request_id}")
    assert detail.status_code == 200 and "private" not in detail.text
    body = detail.json()
    assert body["task"] == confirmed and body["task"]["usage"] is None
    assert body["log_incomplete"]
    assert body["acceptance"]["checked_ids"] == [1, 2]
    assert body["acceptance"]["case_links"] == [
        {"case_id": number, "development_ids": [1], "test_ids": [2]} for number in range(1, 4)
    ]
    assert "指定城市" not in detail.text and "current_task_id" not in body
    assert [row["kind"] for row in body["acceptance"]["checks"]] == [
        "development",
        "test",
        "review",
    ]
    assert body["acceptance"]["checks"][1]["verified_tests"] is None


def _backend_state(plan: str) -> TaskState:
    return TaskState(
        decision=_stopped(Role.BACKEND_DEVELOPER).decision,
        document=RequirementAnalysis.model_validate_json(json.dumps(_DOCUMENT)).to_document(),
        breakdown=TaskBreakdown.model_validate_json(plan),
        dispatch_runs=(),
    )


def test_current_task_activity_requires_fresh_unsaved_call_with_boundary(
    client: TestClient, tmp_path: Path
) -> None:
    state = _backend_state(_development_plan(_BACKEND_TASK)).model_copy(
        update={"status": "unconfirmed"}
    )
    request_id = _insert(state)
    saved, *_ = read_task_snapshots()
    assert saved
    call_id = uuid4().hex
    now = datetime.now(UTC)
    start = _event(
        "request.started", request_id, timestamp=(now - timedelta(seconds=2)).isoformat()
    )
    call = _event(
        "agent.started",
        request_id,
        role=Role.BACKEND_DEVELOPER,
        agent_call_id=call_id,
        timestamp=(now - timedelta(seconds=1)).isoformat(),
    )
    events = tuple(MonitorEvent.model_validate_json(row) for row in (start, call))
    path = tmp_path / "llm.jsonl"
    path.write_text(start + call, encoding="utf-8")
    task_path = f"/api/tasks/{request_id}"
    assert recent_task_call(saved, events[1:], now) is None
    assert recent_task_call(saved, (*events, events[1]), now) is None
    alert = events[1].model_copy(
        update={"event": "execution.silent", "timestamp": now + timedelta(minutes=5)}
    )
    assert recent_task_call(saved, (*events, alert), alert.timestamp) is None
    # 监测宿主重建后仍能看到近期日志，该线索没有证明原执行进程的存活。
    with TestClient(create_app(), base_url=_ORIGIN, headers=_HEADERS) as restarted:
        view = restarted.get(task_path).json()
        assert view["status"] == "unconfirmed" and view["recent_call"] == call_id
        history = restarted.get(
            "/api/tasks/summaries", headers={"accept": "application/vnd.jobpilot.task-history+json"}
        )
        assert history.status_code == 200
        assert history.json()["states"][request_id] == {
            "revision": 2,
            "status": "unconfirmed",
            "delivered": False,
        }
    path.write_text(
        start
        + call
        + _event("request.finished", request_id, status="routed", timestamp=now.isoformat()),
        encoding="utf-8",
    )
    result = client.get(task_path).json()
    assert result["status"] == "unconfirmed" and result["recent_call"] is None


def _run(role: Role, phase: RolePhase, number: int, proof: VerificationEvidence) -> DispatchRun:
    return DispatchRun(
        role=role,
        phase=phase,
        task_id=number,
        model=None,
        effort=None,
        escalated=False,
        context_chars=None,
        reused_reads=None,
        eligible_reads=None,
        agent_call_id=uuid4().hex,
        standard_tools=True,
        proof=proof,
    )


def test_blocked_task_maps_only_planned_case_assignments(client: TestClient) -> None:
    state = _backend_state(
        _development_plan(
            {**_BACKEND_TASK, "case_ids": [1, 3]},
            {**_BACKEND_TASK, "title": "第二项实现", "case_ids": [2]},
        )
    )
    rid = _insert(state.model_copy(update={"status": "blocked", "stop_reason": "agent_error"}))
    body = client.get(f"{_PATH}/{rid}").json()
    assert body["task"]["status"] == "blocked" and body["task"]["phase"] == "task"
    assert body["current_task_id"] == 1 and body["stop_reason"] == "agent_error"
    assert body["task"]["commit_id"] is None and body["acceptance"]["checks"] == []
    assert body["acceptance"]["case_links"] == [
        {"case_id": 1, "development_ids": [1], "test_ids": [3]},
        {"case_id": 2, "development_ids": [2], "test_ids": [3]},
        {"case_id": 3, "development_ids": [1], "test_ids": [3]},
    ]


def test_interrupted_task_keeps_only_evidence_with_saved_receipts(client: TestClient) -> None:
    state = _backend_state(_development_plan(_BACKEND_TASK))
    development = _run(
        Role.BACKEND_DEVELOPER,
        "task",
        1,
        VerificationEvidence(
            changes=1,
            changed_paths=("backend/private_existing.py",),
            tests_passed=2,
            verified_targets=("tests/test_private_existing.py",),
        ),
    )
    test = _run(
        Role.TEST_ENGINEER,
        "test",
        2,
        VerificationEvidence(tests_passed=50, verified_targets=("tests/test_private_latest.py",)),
    )
    extra = _run(
        Role.BACKEND_DEVELOPER,
        "task",
        1,
        VerificationEvidence(
            changes=2, changed_paths=("backend/private_a.py", "backend/private_b.py")
        ),
    )
    state = state.model_copy(
        update={
            "status": "unconfirmed",
            "stop_reason": "monitor_interrupted",
            "dispatch_runs": (development, test, extra),
            "reports": (ExecutionReport.model_validate_json(_completed("private-report")),),
            "interrupted_report": IndependentTestReport.model_validate_json(_PASSED),
        }
    )
    assert state.receipt_runs() == ()
    assert state.receipt_runs(include_interrupted_prefix=True) == (development,)
    wrong_order = state.model_copy(update={"dispatch_runs": (test, development, extra)})
    assert wrong_order.receipt_runs(include_interrupted_prefix=True) == ()
    rid = _insert(state)
    response = client.get(f"{_PATH}/{rid}")
    body = response.json()
    assert response.status_code == 200 and "private" not in response.text
    assert body["task"]["status"] == "unconfirmed" and body["task"]["commit_id"] is None
    assert body["current_task_id"] == 2 and body["stop_reason"] == "monitor_interrupted"
    assert body["acceptance"]["checked_ids"] == [] and body["acceptance"]["changed_count"] == 1
    assert [row["verified_tests"] for row in body["acceptance"]["checks"]] == [2]


def test_detail_scope(client: TestClient, tmp_path: Path) -> None:
    missing = f"{_PATH}/{uuid4().hex}"
    assert client.get(missing).status_code == 404
    assert client.get(missing, headers={"sec-fetch-site": "none"}).status_code == 403
    assert client.get(missing, headers={"origin": "https://example.org"}).status_code == 403
    assert client.get(missing + "?q=1").status_code == 400
    assert client.get(missing + "/").status_code == 404
    assert client.post(missing, headers={"origin": _ORIGIN}, json={}).status_code == 405
    assert not (tmp_path / "db").exists()
    with open_task_store():
        evaluation_id = _insert(_stopped(), evaluation=True)
        rid = _insert(_stopped())
    assert client.get(f"{_PATH}/{evaluation_id}").status_code == 404
    body = client.get(f"{_PATH}/{rid}").json()
    assert body["stop_reason"] == "invalid_receipt"
    assert body["task"]["commit_id"] is None and body["acceptance"]["checked_ids"] == []
    assert "current_task_id" not in body and "case_links" not in body["acceptance"]
    with TestClient(create_app(log_directory=tmp_path), base_url=_ORIGIN, headers=_HEADERS) as api:
        assert api.get(f"{_PATH}/{rid}").status_code == 503


def test_desktop_deliveries_are_separate_and_optional(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = _insert(_stopped())
    delivery = DesktopDelivery(
        commit_id="a" * 40,
        summary="虚构桌面交付",
        recorded_at=datetime(2026, 1, 1, tzinfo=UTC),
        python_tests=12,
        frontend_tests=None,
        browser_verified=None,
        review_passed=True,
    )
    read = Mock(return_value=([delivery], [], 1))
    monkeypatch.setattr("workbench.monitor.backend.daily_api.read_desktop_activity", read)
    report = client.get(_PATH).json()
    assert report["desktop"] == {
        "items": [delivery.model_dump(mode="json")],
        "skipped": 1,
        "unavailable": False,
    }
    assert [row["request_id"] for row in report["items"]] == [rid]
    assert client.get(f"{_PATH}/{delivery.commit_id}").status_code == 404
    read.side_effect = OSError("private record")
    response = client.get(_PATH)
    assert response.status_code == 200 and "private record" not in response.text
    assert response.json()["desktop"] == {"items": [], "skipped": 0, "unavailable": True}
    assert response.json()["items"] == report["items"]


def test_desktop_task_without_delivery_is_visible(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = DesktopTask(
        task_id=uuid4().hex,
        summary="虚构取消任务",
        status="cancelled",
        started_at=datetime(2026, 1, 1, tzinfo=UTC),
        finished_at=datetime(2026, 1, 1, 0, 0, 3, tzinfo=UTC),
        elapsed_ms=3000,
        delivery=None,
    )
    monkeypatch.setattr(
        "workbench.monitor.backend.daily_api.read_desktop_activity", lambda: ([], [task], 0)
    )
    response = client.get(_PATH)
    assert response.status_code == 200
    assert response.json()["desktop"] == {
        "items": [],
        "tasks": [task.model_dump(mode="json")],
        "skipped": 0,
        "unavailable": False,
    }


def test_daily_keeps_desktop_task_when_delivery_digest_is_invalid(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = uuid4().hex
    monkeypatch.setattr("workbench.workflow.desktop_delivery._require_desktop", lambda: owner)
    monkeypatch.setattr("workbench.workflow.desktop_delivery._check_commit", lambda _: None)
    task_id = uuid4().hex
    opened, _ = start_desktop_task(
        DesktopTaskStart(task_id=task_id, summary="虚构开发任务", real_task=True)
    )
    receipt, _ = record_desktop_delivery(
        DesktopRegistration(
            task_id=task_id,
            commit_id="b" * 40,
            summary="虚构独测通过",
            real_task=True,
            python_tests=12,
            review_passed=True,
        )
    )
    with lock_task_store() as db:
        db.execute(
            "UPDATE desktop_deliveries SET digest=X'00' WHERE commit_id=?", (receipt.commit_id,)
        )
    before = (tmp_path / "db").read_bytes()
    response = client.get(_PATH)
    assert response.status_code == 200
    desktop = response.json()["desktop"]
    assert desktop["items"] == [] and desktop["skipped"] == 1
    (row,) = desktop["tasks"]
    assert row["task_id"] == task_id and row["status"] == "unconfirmed"
    assert (
        row["summary"] == opened.summary
        and row["started_at"] == opened.model_dump(mode="json")["started_at"]
    )
    assert row["finished_at"] == receipt.model_dump(mode="json")["recorded_at"]
    assert row["elapsed_ms"] is not None and row["delivery"] is None
    assert receipt.commit_id not in response.text and owner not in response.text
    assert (tmp_path / "db").read_bytes() == before


def test_cancelled_workbench_task_keeps_elapsed_without_finish_event(
    client: TestClient, tmp_path: Path
) -> None:
    cancelled = _insert(_stopped().model_copy(update={"status": "cancelled", "stop_reason": None}))
    requested = _insert(_stopped().model_copy(update={"status": "cancel_requested"}))
    log = tmp_path / "llm.jsonl"
    log.write_text(
        "".join(
            _event("request.started", task)
            + _event("request.cancelled", task, timestamp="2026-12-17T00:00:03+08:00", elapsed_ms=4)
            for task in (cancelled, requested)
        ),
        encoding="utf-8",
    )
    items = {item["request_id"]: item for item in client.get(_PATH).json()["items"]}
    assert items[cancelled]["usage"]["elapsed_ms"] == 5000
    assert items[requested]["usage"]["elapsed_ms"] is None
    assert client.get(f"{_PATH}/{cancelled}").json()["task"] == items[cancelled]


def test_plan_issue_shows_only_latest_whitelisted_planning_failure(
    client: TestClient, tmp_path: Path
) -> None:
    rid = _insert(_stopped())
    unrelated = _insert(_stopped())
    log = tmp_path / "llm.jsonl"
    role = Role.PROJECT_MANAGER
    old_issue = "需求分析 · locations[1] · location_path"
    latest_issue = "文档定稿 · acceptance[0].when · missing"
    start = _event("request.started", rid)
    latest = _event("agent.plan.failed", rid, role=role, plan_issue=latest_issue)
    old = _event("agent.plan.failed", rid, role=role, plan_issue=old_issue)
    end = _event("request.finished", rid, status="error", elapsed_ms=2)
    split = _event("request.confirmed", rid) + _event("request.resumed", rid)
    foreign = _event("agent.plan.failed", unrelated, role=role, plan_issue=old_issue)
    log.write_text(start + old + split + latest + foreign + end, encoding="utf8")
    response = client.get(f"{_PATH}/{rid}")
    assert response.json()["plan_issue"] == latest_issue
    assert "PRIVATE" not in response.text and old_issue not in response.text
    log.write_text(start + old + split + end, encoding="utf8")
    assert "plan_issue" not in client.get(f"{_PATH}/{rid}").json()
    log.write_text(
        start + old + latest + _event("agent.plan.failed", rid, role=role) + end, encoding="utf8"
    )
    assert "plan_issue" not in client.get(f"{_PATH}/{rid}").json()
    forged = _event("agent.plan.failed", rid, role=role, plan_issue="任意路径或原始回执")
    log.write_text(start + forged + end, encoding="utf8")
    result = client.get(f"{_PATH}/{rid}")
    assert "plan_issue" not in result.json() and "任意路径" not in result.text


@pytest.mark.parametrize(("cache", "expected"), [(3, 5), (0, 2), (None, None), (7, None)])
def test_usage_observed_only(
    client: TestClient, tmp_path: Path, cache: int | None, expected: int | None
) -> None:
    rid = _insert(_stopped())
    path = tmp_path / "llm.jsonl"
    events = (
        _event("request.started", rid)
        + _event("intent.started", rid)
        + _event("turn.started", rid)
        + _event("turn.completed", rid, input_tokens=9, cached_input_tokens=2, output_tokens=3)
        + _event("turn.started", rid)
        + _event("tool.failed", rid, tool="command_execution", tool_name="rg", item_id="item_1")
        + _event("turn.completed", rid, input_tokens=6, cached_input_tokens=cache, output_tokens=7)
        + _event("request.finished", rid, status="failed", elapsed_ms=234.5)
    )
    path.write_text(events, encoding="utf8")
    response = client.get(_PATH)
    report = response.json()
    assert report["log_incomplete"] == (expected is None)
    assert report["items"][0]["usage"] == {
        "started": "2026-12-16T23:59:58+08:00",
        "elapsed_ms": 234.5,
        "input_tokens": 15,
        "cached_input_tokens": expected,
        "output_tokens": 10,
        "tool_failures": 1,
    }
    assert "PRIVATE" not in response.text


def test_whole_call_missing_cannot_look_complete(client: TestClient, tmp_path: Path) -> None:
    run = DispatchRun(
        role=Role.PROJECT_MANAGER,
        phase="document",
        task_id=None,
        model=None,
        effort=None,
        escalated=False,
        context_chars=None,
        reused_reads=None,
        eligible_reads=None,
        agent_call_id=uuid4().hex,
    )
    rid = _insert(
        TaskState(
            status="blocked",
            decision=_stopped().decision,
            dispatch_runs=(run,),
        )
    )
    path = tmp_path / "llm.jsonl"
    usage = {"input_tokens": 5, "output_tokens": 2, "cached_input_tokens": 0}
    role = {"role": run.role, "agent_call_id": run.agent_call_id}
    intent = (
        _event("request.started", rid)
        + _event("intent.started", rid)
        + _event("turn.started", rid)
        + _event("turn.completed", rid, **usage)
    )
    events = (
        _event("agent.started", rid, **role)
        + _event("turn.started", rid, **role)
        + _event("turn.completed", rid, **role, **usage)
    )
    finish = _event("request.finished", rid, status="blocked", elapsed_ms=10)
    path.write_text(intent + events + finish, encoding="utf8")
    report = client.get(_PATH).json()
    item = report["items"][0]
    assert not report["log_incomplete"] and item["status"] == "blocked"
    assert item["usage"]["input_tokens"] == 10
    details = client.get(f"{_PATH}/{rid}").json()
    assert details["task"] == item and details["tools"] == []
    assert [call["input_tokens"] for call in details["calls"]] == [5, 5]
    assert [call["first_input_tokens"] for call in details["calls"]] == [None, None]
    path.write_text(intent + finish, encoding="utf8")
    report = client.get(_PATH).json()
    assert report["log_incomplete"] and report["items"][0]["usage"]["input_tokens"] is None
    details = client.get(f"{_PATH}/{rid}").json()
    assert details["log_incomplete"]
    assert [call["input_tokens"] for call in details["calls"]] == [5, None]


def test_detail_retains_role_usage_after_request_start_rotates(
    client: TestClient, tmp_path: Path
) -> None:
    run = DispatchRun(
        role=Role.PROJECT_MANAGER,
        phase="document",
        task_id=None,
        model=None,
        effort=None,
        escalated=False,
        context_chars=None,
        reused_reads=None,
        eligible_reads=None,
        agent_call_id=uuid4().hex,
    )
    rid = _insert(TaskState(status="blocked", decision=_stopped().decision, dispatch_runs=(run,)))
    role = {"role": run.role, "agent_call_id": run.agent_call_id}
    request_start = _event("request.started", rid)
    start = _event("agent.started", rid, **role)
    elapsed = _event("chain.completed", rid, elapsed_ms=500, **role)
    turns = _event("turn.started", rid, **role) + _event(
        "turn.completed", rid, input_tokens=20, cached_input_tokens=6, output_tokens=2, **role
    )
    noise = ""
    for other in (
        {**role, "agent_call_id": uuid4().hex},
        {**role, "role": Role.BACKEND_DEVELOPER},
    ):
        noise += _event("agent.started", rid, **other)
        noise += _event("chain.completed", rid, elapsed_ms=999, **other)
        noise += _event("turn.started", rid, **other)
        noise += _event("turn.completed", rid, input_tokens=99, **other)
    for events, expected in (
        (start + elapsed + turns, (500, 20, 6, 2)),
        (elapsed + turns, (None, None, None, None)),
        (start + turns, (None, 20, 6, 2)),
        (
            start + elapsed + _event("turn.completed", rid, input_tokens=20, **role),
            (500, None, None, None),
        ),
        (request_start * 2 + start + elapsed + turns, (None, None, None, None)),
        (start + request_start + elapsed + turns, (None, None, None, None)),
        (elapsed + start + turns, (None, 20, 6, 2)),
        (turns + start + elapsed, (500, None, None, None)),
    ):
        (tmp_path / "llm.jsonl").write_text(events + noise, encoding="utf8")
        response = client.get(f"{_PATH}/{rid}")
        assert response.status_code == 200
        body = response.json()
        assert body["task"]["usage"] is None and body["log_incomplete"] is True
        call = body["calls"][1]
        assert (
            call["elapsed_ms"],
            call["input_tokens"],
            call["cached_input_tokens"],
            call["output_tokens"],
        ) == expected


def test_detail_associates_tools_and_trusted_first_response(
    client: TestClient, tmp_path: Path
) -> None:
    call_id = uuid4().hex
    run = DispatchRun(
        role=Role.PROJECT_MANAGER,
        phase="document",
        task_id=None,
        model=None,
        effort=None,
        escalated=False,
        context_chars=None,
        reused_reads=None,
        eligible_reads=None,
        agent_call_id=call_id,
    )
    rid = _insert(TaskState(status="blocked", decision=_stopped().decision, dispatch_runs=(run,)))
    role = {"role": run.role, "agent_call_id": call_id}
    tool = dict(**role, tool="command_execution", tool_name="rg", item_id="item_1")
    events = (
        _event("request.started", rid)
        + _event("intent.started", rid)
        + _event("turn.started", rid)
        + _event("turn.completed", rid, input_tokens=9, cached_input_tokens=2, output_tokens=3)
        + _event("agent.started", rid, **role)
        + _event("turn.started", rid, **role)
        + _event("tool.started", rid, **tool)
        + _event("tool.failed", "another-request", **tool, elapsed_ms=999)
        + _event("tool.failed", rid, **tool, elapsed_ms=140)
        + _event(
            "turn.completed",
            rid,
            **role,
            input_tokens=20,
            cached_input_tokens=10,
            output_tokens=3,
            first_input_tokens=6,
            first_cached_input_tokens=3,
            responses=2,
        )
        + _event("chain.completed", rid, **role, elapsed_ms=500)
        + _event("request.finished", rid, status="blocked", elapsed_ms=800)
    )
    (tmp_path / "llm.jsonl").write_text(events, encoding="utf8")
    body = client.get(f"{_PATH}/{rid}").json()
    observed = body["calls"][1]
    assert (observed["input_tokens"], observed["first_input_tokens"], observed["responses"]) == (
        20,
        6,
        2,
    )
    assert observed["run"]["phase"] == "document" and observed["elapsed_ms"] == 500
    assert body["task"]["usage"]["tool_failures"] == 1
    assert len(body["tools"]) == 1
    assert body["tools"][0]["agent_call_id"] == call_id and body["tools"][0]["elapsed_ms"] == 140
    assert body["tools"][0]["phase"] == "document" and body["tools"][0]["failed"] == 1


def test_history_damage_and_rotation_preserve_tasks(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = _insert(_stopped())
    path = tmp_path / "llm.jsonl"
    start = _event("request.started", rid)
    path.write_text(
        start
        + _event("intent.started", rid)
        + _event("turn.started", rid)
        + "bad\n"
        + _event("turn.completed", rid, output_tokens=2),
        encoding="utf8",
    )
    report = client.get(_PATH).json()
    usage = report["items"][0]["usage"]
    assert report["log_incomplete"] and usage["elapsed_ms"] is None
    assert usage["input_tokens"] is usage["cached_input_tokens"] is None
    assert usage["output_tokens"] == 2
    for events in (start + start, _event("request.finished", rid)):
        path.write_text(events, encoding="utf8")
        report = client.get(_PATH).json()
        assert report["log_incomplete"] and report["items"][0]["usage"] is None
    monkeypatch.setattr(
        "workbench.monitor.backend.daily_api.iter_history", Mock(side_effect=OSError("private"))
    )
    response = client.get(_PATH)
    assert "private" not in response.text
    report = response.json()
    assert report["log_incomplete"] and report["items"][0]["request_id"] == rid
    assert report["items"][0]["usage"] is None
