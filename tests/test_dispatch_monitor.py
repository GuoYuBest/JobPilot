"""用虚构快照核对原任务详情，无需启动工作台或连接真实任务库。"""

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


def test_dispatch_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    task = DevelopmentTask(
        request_id="b" * 32, revision=1, request=ChatRequest(text="private-original")
    )
    monkeypatch.setattr(task_api, "get_development_task", lambda _: task)
    app = FastAPI()
    app.include_router(task_api.create_task_router())
    path = f"/api/tasks/{task.request_id}"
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
        old = client.get(path).json()
        assert old["dispatch"] is None and old["dispatch_runs"] == []
        state = TaskState(
            decision=IntentDecision(
                intent="execution",
                summary="字段测试",
                targets=[Target(role=Role.TEST_ENGINEER, capability="test")],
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
        task = task.model_copy(update={"state": state, "revision": 2})
        response = client.get(path)
        assert response.status_code == 200 and "private-" not in response.text
        view = response.json()
        assert view["dispatch"] == dispatch.model_dump(mode="json")
        assert view["dispatch_runs"] == [run.model_dump(mode="json")]
        assert view["dispatch_runs"][0]["context_chars"] is None
        assert view["dispatch_runs"][0]["reused_reads"] == 0
        assert view["requires_execution_authorization"] and view["completed_ids"] == []
