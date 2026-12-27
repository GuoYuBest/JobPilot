"""旧任务接口只提供历史读取，退役的决策路径不接触任务存储。"""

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
from workbench.workflow.chat_request import ChatRequest
from workbench.workflow.intent import RequirementDocument, TaskBreakdown, WorkTask
from workbench.workflow.intent.dispatch import DispatchPlan
from workbench.workflow.intent.intent_recognition import IntentDecision, Target
from workbench.workflow.task_store import (
    DevelopmentTask,
    TaskSession,
    get_development_task,
    open_task_store,
)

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


def _prepare_plan(
    *,
    source: Literal["manual", "chat"] | None = None,
) -> TaskSession:
    session = _waiting_session(source=source)
    session.save(
        decision=IntentDecision(
            intent="execution",
            summary="演示",
            targets=[Target(role=Role.BACKEND_DEVELOPER, capability="backend", optional=False)],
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
                    role=Role.BACKEND_DEVELOPER,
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


@pytest.mark.parametrize("action", ["confirm", "cancel", "supplement"])
def test_old_decisions_are_retired_before_task_access(
    client: TestClient,
    action: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="uvicorn.monitor")
    task = _prepare_plan().task
    task_reader = Mock(side_effect=AssertionError("退役入口不得读取任务"))
    monkeypatch.setattr("workbench.monitor.backend.task_api.read_task_snapshot", task_reader)
    endpoint = f"/api/tasks/{task.request_id}/decisions"
    response = client.post(
        endpoint,
        headers={**_SITE, "Origin": _ORIGIN, "X-JobPilot-Decision": "private-stale-token"},
        json={
            "action": action,
            "expected_revision": task.revision,
            "authorize_execution": True,
            "clarification": "private-input",
        },
    )
    assert response.status_code == 410
    assert response.json() == {"detail": "旧任务决策入口已退役，历史记录可查。"}
    task_reader.assert_not_called()
    assert get_development_task(task.request_id) == task
    assert "private" not in response.text and "private" not in caplog.text


def test_retired_decision_path_retains_same_origin_boundary(client: TestClient) -> None:
    task = _waiting_session().task
    path = f"/api/tasks/{task.request_id}"
    payload = {"action": "cancel", "expected_revision": task.revision}
    for headers in ({}, {"Sec-Fetch-Site": "cross-site"}, {**_SITE}, {**_SITE, "Origin": "null"}):
        assert client.post(path + "/decisions", json=payload, headers=headers).status_code == 403
    assert client.get(path, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert get_development_task(task.request_id) == task


@pytest.mark.parametrize("source", [None, "chat", "manual"])
def test_archived_plan_stays_readable_without_actions(
    client: TestClient, source: Literal["manual", "chat"] | None
) -> None:
    task = _prepare_plan(source=source).task
    path = f"/api/tasks/{task.request_id}"
    response = client.get(path, headers=_SITE)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    view = response.json()
    assert view["revision"] == task.revision and view["status"] == "waiting_confirmation"
    assert view["question"] == "确认执行？"
    assert view["scope"] == "单个字段"
    assert [item["role"] for item in view["tasks"]] == ["backend_developer", "test_engineer"]
    assert view["actions"] == []
    assert view["decision_token"] is None and not view["requires_execution_authorization"]
    assert "private-original" not in response.text
    assert client.get("/api/tasks", headers=_SITE).json() == [task.request_id]
    assert get_development_task(task.request_id) == task


def test_unknown_outcome_keeps_historical_status(client: TestClient) -> None:
    session = _waiting_session()
    session.claim(session.task.revision, "日期")
    session.save(status="unconfirmed")
    path = f"/api/tasks/{session.request_id}"
    response = client.get(path, headers=_SITE)
    assert response.status_code == 200
    view = response.json()
    assert view["status"] == "unconfirmed" and view["stop_reason"] == "unknown_result"
    assert view["actions"] == [] and not view["completed_ids"]
    assert get_development_task(session.request_id) == session.task


def test_missing_dispatch_history_returns_read_failure_without_changing_snapshot(
    client: TestClient,
) -> None:
    task = _waiting_session().task
    path = f"/api/tasks/{task.request_id}"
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
            assert db.execute("SELECT revision, snapshot, digest FROM tasks").fetchone() == (
                task.revision,
                snapshot,
                digest,
            )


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
