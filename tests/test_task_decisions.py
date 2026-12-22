"""虚构快照与进程内 HTTP 请求，拒绝路径不得启动任何模型。"""

import hashlib
import json
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Literal
from unittest.mock import Mock
from uuid import uuid4

import pytest
from dispatch_cases import make_dispatch
from fastapi.testclient import TestClient

from backend.config import DevelopmentLogSettings, DevelopmentSettings
from workbench.agents import Role
from workbench.logger import shutdown_llm_logging
from workbench.monitor.backend.monitor_api import create_app
from workbench.workflow.entry import (
    ChatRequest,
    DevelopmentTask,
    TaskDecision,
    decide_development_task,
    get_development_task,
    resume_development,
)
from workbench.workflow.intent import RequirementDocument, TaskBreakdown, WorkTask
from workbench.workflow.intent.dispatch import DispatchPlan
from workbench.workflow.intent.intent_recognition import IntentDecision, Target
from workbench.workflow.intent.task_state import TaskCancelledError
from workbench.workflow.task_store import TaskConflictError, TaskSession, open_task_store

_ORIGIN = "http://127.0.0.1:8765"
_SITE = {"Sec-Fetch-Site": "same-origin"}


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    settings = DevelopmentSettings(
        enabled=True,
        auto_route=True,
        allow_writes=True,
        logging=DevelopmentLogSettings(directory=tmp_path),
    )
    service = Mock(side_effect=AssertionError("不应启动模型"))
    monkeypatch.setattr("backend.config._development", settings)
    monkeypatch.setattr("workbench.workflow.entry._get_service", service)
    monkeypatch.setattr(
        "workbench.workflow.task_store._get_task_path", lambda: tmp_path / "test.db"
    )
    monkeypatch.delenv("JOBPILOT_CODEX_CHILD", raising=False)
    try:
        with TestClient(create_app(tmp_path), base_url=_ORIGIN) as monitor:
            yield monitor
    finally:
        shutdown_llm_logging()
        service.assert_not_called()


def _waiting_session(*, source: Literal["manual", "chat"] | None = None) -> TaskSession:
    session = TaskSession(
        DevelopmentTask(
            request_id=uuid4().hex,
            request=ChatRequest(text="private-original 修改演示字段"),
            source=source,
        )
    )
    session.save(status="waiting_confirmation", question="选择日期还是城市？")
    return session


def _headers(client: TestClient, path: str) -> dict[str, str]:
    view = client.get(path, headers=_SITE)
    assert view.status_code == 200 and view.headers["cache-control"] == "no-store"
    return {**_SITE, "Origin": _ORIGIN, "X-JobPilot-Decision": view.json()["decision_token"]}


def test_requires_same_origin_and_current_task_token(
    client: TestClient, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="uvicorn.monitor")
    task, other = _waiting_session().task, _waiting_session().task
    path = f"/api/tasks/{task.request_id}"
    endpoint = path + "/decisions"
    payload = {"action": "cancel", "expected_revision": task.revision}
    for site in ({}, {"Sec-Fetch-Site": "cross-site"}):
        refused = client.get(path, headers=site)
        assert refused.status_code == 403
        assert "preflight_checks" not in refused.json()
    assert client.get(path, headers=_SITE).json()["preflight_checks"] == []
    assert client.get("/api/tasks", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    headers = _headers(client, path)
    for name in headers:
        missing = {key: value for key, value in headers.items() if key != name}
        assert client.post(endpoint, json=payload, headers=missing).status_code == 403
    for forged in (
        {"Origin": "null"},
        {"Origin": "http://127.0.0.1:5000"},
        {"Sec-Fetch-Site": "same-site"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Host": "example.org", "Origin": "http://example.org"},
        {"Host": "localhost:8765", "Origin": "http://localhost:8765"},
        {"X-JobPilot-Decision": "private-token"},
    ):
        assert client.post(endpoint, json=payload, headers=headers | forged).status_code == 403
    assert client.post(endpoint + "?raw=private", json=payload, headers=headers).status_code == 400
    assert client.post(endpoint, content="private", headers=headers).status_code == 415
    for request_id, code in ((other.request_id, 403), (uuid4().hex, 404), ("invalid", 404)):
        response = client.post(f"/api/tasks/{request_id}/decisions", json=payload, headers=headers)
        assert response.status_code == code
    with TestClient(create_app(tmp_path), base_url=_ORIGIN) as restarted:
        assert restarted.post(endpoint, json=payload, headers=headers).status_code == 403
    assert get_development_task(task.request_id) == task
    assert get_development_task(other.request_id) == other
    assert "private" not in caplog.text and headers["X-JobPilot-Decision"] not in caplog.text


@pytest.mark.parametrize(
    "fields",
    [
        {"action": "cancel", "clarification": "private"},
        {"action": "cancel", "expected_revision": True},
        {"action": "cancel", "expected_revision": "1"},
        {"action": "supplement", "clarification": "  "},
        {"action": "supplement", "clarification": "x" * 4097},
        {"action": "supplement", "clarification": "private", "authorize_execution": True},
        {"action": "confirm", "authorize_execution": "true"},
        {"action": "confirm", "authorize_execution": 1},
        {"action": "confirm", "authorize_execution": True, "clarification": "private"},
        {"action": "confirm", "authorize_execution": False, "role": "backend_developer"},
        {"action": "confirm", "authorize_execution": True, "scope": "private"},
        {"action": "confirm", "authorize_execution": True, "execute": True},
        {"action": "confirm", "authorize_execution": True, "request_id": uuid4().hex},
        {"action": "confirm", "authorize_execution": True, "command": "private"},
        {"action": "confirm", "authorize_execution": True, "source": "manual"},
        {"action": "confirm"},
        {"action": "new"},
    ],
)
def test_forbids_ambiguous_or_extra_decision_fields(
    client: TestClient, fields: dict[str, object]
) -> None:
    task = _waiting_session().task
    path = f"/api/tasks/{task.request_id}"
    response = client.post(
        path + "/decisions",
        headers=_headers(client, path),
        json={"expected_revision": task.revision, **fields},
    )
    assert response.status_code == 422 and "private" not in response.text
    assert get_development_task(task.request_id) == task


def test_supplement_stales_old_confirm_and_cancel_is_terminal(client: TestClient) -> None:
    task = _waiting_session().task
    path = f"/api/tasks/{task.request_id}"
    endpoint = path + "/decisions"
    headers = _headers(client, path)
    confirm = {
        "action": "confirm",
        "authorize_execution": False,
        "expected_revision": task.revision,
    }
    assert client.post(endpoint, headers=headers, json=confirm).status_code == 409
    assert (
        client.post(
            endpoint, headers=headers, json=confirm | {"authorize_execution": True}
        ).status_code
        == 403
    )
    payload = {
        "action": "supplement",
        "expected_revision": task.revision,
        "clarification": "x" * 4096,
    }
    assert client.post(endpoint, headers=headers, json=payload).status_code == 200
    assert client.post(endpoint, headers=headers, json=confirm).status_code == 409
    revision = task.revision + 1
    assert (
        client.post(
            endpoint, headers=headers, json=confirm | {"expected_revision": revision}
        ).status_code
        == 403
    )
    fresh = _headers(client, path)
    assert (
        client.post(
            endpoint, headers=fresh, json=payload | {"expected_revision": revision}
        ).status_code
        == 409
    )
    cancel = {"action": "cancel", "expected_revision": revision}
    assert client.post(endpoint, headers=fresh, json=cancel).status_code == 200
    assert client.post(endpoint, headers=fresh, json=cancel).status_code == 409
    done = client.get(path, headers=_SITE).json()
    assert done["status"] == "cancelled" and done["repair_rounds"] == 0 and not done["actions"]
    assert [item["action"] for item in done["timeline"]] == ["supplement", "cancel"]
    assert client.get("/api/tasks", headers=_SITE).json() == [task.request_id]


def _prepare_plan(
    role: Role = Role.BACKEND_DEVELOPER,
    capability: str = "backend",
    planned_role: Role = Role.BACKEND_DEVELOPER,
    *,
    source: Literal["manual", "chat"] | None = None,
) -> TaskSession:
    session = _waiting_session(source=source)
    session.save(
        decision=IntentDecision(
            intent="execution",
            summary="演示",
            targets=[Target(role=role, capability=capability, optional=False)],
        ),
        document=RequirementDocument(
            verdict="ready",
            goal="演示",
            scope="单个字段",
            acceptance="校验非空",
            questions="",
            reverse="演示",
            counterexample="空值",
            conflict="仅本地",
            feasibility="模拟",
        ),
        breakdown=TaskBreakdown(
            dispatch=DispatchPlan.model_validate_json(json.dumps(make_dispatch(1, 2, 0))),
            tasks=(
                WorkTask(
                    title="演示",
                    role=planned_role,
                    priority="P0",
                    dependsOn=(),
                    acceptance="非空",
                ),
                WorkTask(
                    title="独立验证",
                    role=Role.TEST_ENGINEER,
                    priority="P0",
                    dependsOn=(1,),
                    acceptance="非空",
                ),
            ),
        ),
        question="确认执行？",
    )
    return session


@pytest.mark.parametrize("source", [None, "chat"])
def test_closed_auto_route_denies_non_manual_plans(
    client: TestClient, source: Literal["chat"] | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = _prepare_plan(source=source).task
    path = f"/api/tasks/{task.request_id}"
    headers = _headers(client, path)
    monkeypatch.setattr(
        "backend.config._development",
        DevelopmentSettings(enabled=True, auto_route=False, allow_writes=True),
    )
    confirm = {
        "action": "confirm",
        "expected_revision": task.revision,
        "authorize_execution": True,
    }
    response = client.post(path + "/decisions", headers=headers, json=confirm)
    assert response.status_code == 403
    refused = resume_development(task.request_id, expected_revision=task.revision, execute=True)
    assert refused.status == "unavailable" and "当前配置不允许继续" in refused.message
    assert get_development_task(task.request_id) == task


def test_changed_scope_rejects_old_token_even_with_current_revision(client: TestClient) -> None:
    session = _prepare_plan()
    path = f"/api/tasks/{session.request_id}"
    headers = _headers(client, path)
    old = session.task
    assert old.state.document
    session.save(document=old.state.document.model_copy(update={"scope": "private-new-scope"}))
    current = client.get(path, headers=_SITE).json()
    assert current["scope"] == "private-new-scope" and current["requires_execution_authorization"]
    assert current["decision_token"] != headers["X-JobPilot-Decision"]
    for revision, expected in ((old.revision, 409), (current["revision"], 403)):
        response = client.post(
            path + "/decisions",
            headers=headers,
            json={"action": "confirm", "expected_revision": revision, "authorize_execution": True},
        )
        assert response.status_code == expected and "private-" not in response.text
    assert get_development_task(session.request_id) == session.task
    assert not session.task.timeline


def test_development_plan_without_test_role_cannot_gain_authority(client: TestClient) -> None:
    saved = _prepare_plan().task
    path = f"/api/tasks/{saved.request_id}"
    headers = _headers(client, path)
    data = saved.model_dump(mode="json", by_alias=True)
    plan = data["state"]["breakdown"]
    plan["tasks"].pop()
    plan["dispatch"] = make_dispatch(1, 0)
    snapshot = json.dumps(data)
    with open_task_store() as db:
        db.execute(
            "UPDATE tasks SET snapshot=?, digest=? WHERE request_id=?",
            (snapshot, hashlib.sha256(snapshot.encode()).digest(), saved.request_id),
        )
    response = client.post(
        path + "/decisions",
        headers=headers,
        json={
            "action": "confirm",
            "expected_revision": saved.revision,
            "authorize_execution": True,
        },
    )
    assert response.status_code == 503
    with open_task_store() as db:
        assert db.execute(
            "SELECT revision, snapshot FROM tasks WHERE request_id=?", (saved.request_id,)
        ).fetchone() == (saved.revision, snapshot)


@pytest.mark.parametrize(
    "reason",
    [
        "child",
        "disabled",
        "auto_route",
        "allow_writes",
        "role",
        "capability",
        "plan",
        "grant",
        "scope",
    ],
)
def test_rechecks_host_scope_and_roles(
    client: TestClient, reason: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    role = Role.CODE_REVIEWER if reason == "role" else Role.BACKEND_DEVELOPER
    capability = "review" if reason in ("role", "capability") else "backend"
    planned_role = Role.FRONTEND_DEVELOPER if reason == "plan" else Role.BACKEND_DEVELOPER
    task = _prepare_plan(role, capability, planned_role).task
    path = f"/api/tasks/{task.request_id}"
    headers = _headers(client, path)
    if reason == "child":
        monkeypatch.setenv("JOBPILOT_CODEX_CHILD", "1")
    elif reason in ("disabled", "auto_route", "allow_writes"):
        settings = DevelopmentSettings(
            enabled=reason != "disabled",
            auto_route=reason != "auto_route",
            allow_writes=reason != "allow_writes",
        )
        monkeypatch.setattr("backend.config._development", settings)
    if reason == "scope":
        forged = task.model_copy(update={"request": ChatRequest(text="替换原任务")})
        with pytest.raises(TaskConflictError):
            decide_development_task(
                forged,
                TaskDecision(
                    action="confirm", expected_revision=task.revision, authorize_execution=True
                ),
            )
    else:
        response = client.post(
            path + "/decisions",
            headers=headers,
            json={
                "action": "confirm",
                "expected_revision": task.revision,
                "authorize_execution": reason != "grant",
            },
        )
        assert response.status_code == 403
    assert get_development_task(task.request_id) == task


def test_cancel_before_launch_fences_claimed_worker(client: TestClient) -> None:
    session = _waiting_session()
    session.claim(session.task.revision, "日期")
    path = f"/api/tasks/{session.request_id}"
    response = client.post(
        path + "/decisions",
        headers=_headers(client, path),
        json={"action": "cancel", "expected_revision": session.task.revision},
    )
    assert response.status_code == 200 and response.json()["status"] == "cancelled"
    with pytest.raises(TaskCancelledError):
        session.save(status="unconfirmed")
    assert get_development_task(session.request_id) == session.task


def test_unknown_outcome_never_becomes_cancelled_or_resumable(client: TestClient) -> None:
    session = _waiting_session()
    session.claim(session.task.revision, "日期")
    session.save(status="unconfirmed")
    path = f"/api/tasks/{session.request_id}"
    headers = _headers(client, path)
    payload = {
        "action": "confirm",
        "authorize_execution": False,
        "expected_revision": session.task.revision,
    }
    assert client.post(path + "/decisions", headers=headers, json=payload).status_code == 409
    response = client.post(
        path + "/decisions",
        headers=headers,
        json={"action": "cancel", "expected_revision": session.task.revision},
    )
    assert response.json()["status"] == "cancel_requested"
    current = client.get(path, headers=_SITE).json()
    assert current["status"] == "cancel_requested" and not current["actions"]
    assert current["repair_rounds"] == 0 and current["decision_token"] is None
    assert not current["completed_ids"]


def test_untracked_continuation_stops_before_model(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    task = _waiting_session().task
    path = f"/api/tasks/{task.request_id}"
    settings = DevelopmentSettings(
        enabled=True,
        auto_route=True,
        allow_writes=True,
        logging=DevelopmentLogSettings(level="WARNING", directory=tmp_path),
    )
    monkeypatch.setattr("backend.config._development", settings)
    response = client.post(
        path + "/decisions",
        headers=_headers(client, path),
        json={
            "action": "confirm",
            "authorize_execution": False,
            "expected_revision": task.revision,
            "clarification": "仅限演示字段",
        },
    )
    assert response.status_code == 202
    current = client.get(path, headers=_SITE).json()
    assert current["status"] == "unconfirmed" and current["actions"] == ["cancel"]
    assert current["repair_rounds"] == 0 and current["timeline"][0]["authorized"] is False


def test_missing_dispatch_history_is_read_only_and_does_not_fail_execution(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = _waiting_session().task
    path = f"/api/tasks/{task.request_id}"
    headers = _headers(client, path)
    events = Mock()
    monkeypatch.setattr("workbench.monitor.backend.task_api.log_event", events)
    data = task.model_dump(mode="json", by_alias=True)
    del data["state"]["dispatch_runs"]
    with open_task_store() as db:
        for case in ("current", "wrong_revision", "wrong_id", "bad_digest", "legacy"):
            candidate = dict(data)
            if case != "current":
                del candidate["schema_version"]
            if case == "wrong_revision":
                candidate["revision"] += 1
            if case == "wrong_id":
                candidate["request_id"] = uuid4().hex
            snapshot = json.dumps(candidate)
            digest = (
                b"damaged" if case == "bad_digest" else hashlib.sha256(snapshot.encode()).digest()
            )
            db.execute("UPDATE tasks SET snapshot=?, digest=?", (snapshot, digest))
            response = client.get(path, headers=_SITE)
            assert response.status_code == 503 and "private" not in response.text
            assert response.headers.get("X-JobPilot-Snapshot") == (
                "missing-dispatch-history" if case == "legacy" else None
            )
            assert set(response.json()) == {"detail"}
            events.assert_not_called()
        result = client.post(
            path + "/decisions", headers=headers, json={"action": "cancel", "expected_revision": 1}
        )
        assert result.status_code == 503 and "X-JobPilot-Snapshot" not in result.headers
        assert db.execute("SELECT revision, snapshot, digest FROM tasks").fetchone() == (
            task.revision,
            snapshot,
            digest,
        )


def test_damaged_task_cannot_issue_decisions_or_disclose_error(client: TestClient) -> None:
    task = _waiting_session().task
    path = f"/api/tasks/{task.request_id}"
    headers = _headers(client, path)
    with open_task_store() as db:
        db.execute("UPDATE tasks SET snapshot = 'private-damaged'")
    for response in (
        client.get(path, headers=_SITE),
        client.post(
            path + "/decisions", headers=headers, json={"action": "cancel", "expected_revision": 1}
        ),
    ):
        assert response.status_code == 503 and "private" not in response.text


def test_summary_list_is_private_and_tolerates_one_bad_task(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    path = "/api/tasks/summaries"
    assert client.get(path).status_code == 403
    assert client.get(path, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.get(path + "?all=1", headers=_SITE).status_code == 400
    assert client.get(path, headers=_SITE).json() == {}
    waiting = _waiting_session().task
    planned = _prepare_plan().task
    broken = _waiting_session().task
    other = uuid4().hex
    monkeypatch.setattr(
        "workbench.monitor.backend.task_api.read_request_summaries",
        lambda: {planned.request_id: "先前摘要", other: "讨论方案"},
    )
    with open_task_store() as db:
        db.execute(
            "UPDATE tasks SET snapshot='private-bad' WHERE request_id=?", (broken.request_id,)
        )
    response = client.get(path, headers=_SITE)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert response.json() == {
        planned.request_id: "演示",
        other: "讨论方案",
    }
    assert "跳过无法核实的任务摘要" in caplog.text and "private-" not in caplog.text
    assert waiting.request_id not in response.json() and waiting.request.text not in response.text
