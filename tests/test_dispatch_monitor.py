"""用虚构快照核对原任务详情，无需启动工作台或连接真实任务库。"""

import hashlib
import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from workbench.agents import Role
from workbench.monitor.backend import task_api
from workbench.workflow.entry import ChatRequest, DevelopmentTask
from workbench.workflow.intent import RequirementDocument, TaskBreakdown, WorkTask
from workbench.workflow.intent.dispatch import Assignment, DispatchPlan, DispatchRun
from workbench.workflow.intent.intent_recognition import IntentDecision, Target
from workbench.workflow.intent.task_state import TaskState
from workbench.workflow.task_store import TaskSession, open_task_store


def test_dispatch_snapshot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        "workbench.workflow.task_store._get_task_path", lambda: tmp_path / "test.db"
    )
    session = TaskSession(
        DevelopmentTask(request_id="b" * 32, request=ChatRequest(text="private-original"))
    )
    session.save()
    app = FastAPI()
    app.include_router(task_api.create_task_router())
    path = f"/api/tasks/{session.request_id}"
    dispatch = DispatchPlan(
        difficulty="L1",
        risk="low",
        strategy="single",
        reason="验证单个字段",
        assignments=(Assignment(task_id=1, effort="low", locations=(2,)),),
    )
    run = DispatchRun.from_metrics(
        Role.PROJECT_MANAGER, "document", None, {"model": "fixture"}, (0, 0), (0, 1), None
    )
    with TestClient(app) as client:
        unplanned = client.get(path).json()
        assert unplanned["dispatch"] is None and unplanned["dispatch_runs"] == []
        state = TaskState(
            decision=IntentDecision(
                intent="execution",
                summary="字段测试",
                targets=[Target(role=Role.TEST_ENGINEER, capability="test", optional=False)],
            ),
            document=RequirementDocument(
                verdict="ready",
                goal="演示",
                scope="单字段",
                acceptance="校验非空",
                questions="",
                reverse="private-reverse",
                counterexample="空值",
                conflict="仅本地",
                feasibility="模拟",
            ),
            breakdown=TaskBreakdown(
                tasks=(
                    WorkTask(
                        title="验证字段",
                        role=Role.TEST_ENGINEER,
                        priority="P1",
                        dependsOn=(),
                        acceptance="校验非空",
                    ),
                ),
                dispatch=dispatch,
            ),
            dispatch_runs=(run,),
        )
        session.save(**dict(state))
        response = client.get(path)
        assert response.status_code == 200 and "private-" not in response.text
        view = response.json()
        assert view["dispatch"] == dispatch.model_dump(mode="json")
        assert view["dispatch_runs"] == [
            run.model_dump(mode="json", exclude={"standard_tools", "proof"})
        ]
        assert view["dispatch_runs"][0]["context_chars"] is None
        assert view["dispatch_runs"][0]["reused_reads"] == 0
        assert view["requires_execution_authorization"] and view["completed_ids"] == []

        def invalid_run(phase: str, number: int | None) -> str:
            data = session.task.model_dump(mode="json", by_alias=True)
            data["state"]["dispatch_runs"][0].update(phase=phase, task_id=number)
            return json.dumps(data)

        # 即使校验和正确，缺项或调用编号与阶段、计划不符也不能恢复或补写任务。
        for snapshot in (
            invalid_run("review", 0),
            invalid_run("breakdown", 1),
            invalid_run("task", None),
            invalid_run("test", 0),
            invalid_run("repair", 2),
            session.task.model_dump_json(by_alias=True, exclude={"state"}),
            session.task.model_dump_json(by_alias=True, exclude={"state": {"reports"}}),
            session.task.model_dump_json(
                by_alias=True, exclude={"state": {"breakdown": {"dispatch"}}}
            ),
            session.task.model_dump_json(by_alias=True, exclude={"state": {"dispatch_runs"}}),
        ):
            digest = hashlib.sha256(snapshot.encode()).digest()
            with open_task_store() as db:
                db.execute("UPDATE tasks SET snapshot = ?, digest = ?", (snapshot, digest))
                for result in (
                    client.get(path),
                    client.post(
                        path + "/decisions",
                        headers={"X-JobPilot-Decision": view["decision_token"]},
                        json={"action": "cancel", "expected_revision": view["revision"]},
                    ),
                ):
                    assert result.status_code == 503 and "快照格式" in result.json()["detail"]
                    assert "private-" not in result.text
                assert db.execute("SELECT revision, snapshot, digest FROM tasks").fetchall() == [
                    (view["revision"], snapshot, digest)
                ]
