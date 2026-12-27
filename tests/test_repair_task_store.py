"""使用隔离 SQLite 验证历史关联修复仍可读取。"""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Literal
from uuid import uuid4

import pytest
from dispatch_cases import make_dispatch

from backend.config import DevelopmentLogSettings, DevelopmentSettings
from backend.config.settings import CaptureSettings
from workbench.agents import LEGACY_ROLE_CAPABILITIES, Role
from workbench.logger import shutdown_llm_logging
from workbench.workflow.chat_request import ChatRequest
from workbench.workflow.intent.intent_recognition import IntentDecision, Target
from workbench.workflow.intent.task_state import StopReason, TaskState, TaskStatus
from workbench.workflow.intent.work_plan import RequirementAnalysis, TaskBreakdown
from workbench.workflow.task_decisions import (
    DecisionDeniedError,
    TaskDecision,
    apply_task_decision,
    get_decision_actions,
)
from workbench.workflow.task_store import (
    DevelopmentTask,
    RepairOrigin,
    TaskConflictError,
    TaskSession,
    list_development_task_ids,
    read_repair_task,
    read_task_snapshot,
    repair_task_id,
    reserve_repair_task,
)

_GOAL = "核实并修复工作台前端开工签收能力缺口"


@pytest.fixture
def repair_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    path = tmp_path / "repair.db"
    settings = DevelopmentSettings(
        auto_route=False,
        enabled=True,
        allow_writes=True,
        capture=CaptureSettings(enabled=False),
        logging=DevelopmentLogSettings(directory=tmp_path),
    )
    monkeypatch.setattr("workbench.workflow.task_store._get_task_path", lambda: path)
    monkeypatch.setattr("backend.config._development", settings)
    monkeypatch.delenv("JOBPILOT_CODEX_CHILD", raising=False)
    try:
        yield path
    finally:
        shutdown_llm_logging()


def _original(
    *,
    role: Role = Role.FRONTEND_DEVELOPER,
    source: Literal["manual", "chat"] | None = "manual",
    status: TaskStatus = "blocked",
    reason: StopReason = "preflight_unsupported",
    is_evaluation: bool = False,
    requires_preflight: bool = True,
) -> DevelopmentTask:
    analysis = RequirementAnalysis.model_validate(
        {
            "verdict": "ready",
            "goal": "演示过滤功能",
            "scope": "虚构页面和模拟用例",
            "questions": "",
            "reverse": "反向核对异常分支",
            "counterexample": "空输入显示提示",
            "conflict": "界面契约一致",
            "feasibility": "使用隔离夹具",
            "acceptance": (
                {
                    "kind": "normal",
                    "when": "有查询参数",
                    "expected": "按参数返回结果",
                    "requires_preflight": requires_preflight,
                },
                {"kind": "boundary", "when": "无查询参数", "expected": "显示空结果"},
            ),
            "locations": (),
            "single_delivery": None,
        }
    )
    document = analysis.to_document()
    plan = TaskBreakdown.model_validate_json(
        json.dumps(
            {
                "dispatch": make_dispatch(0, 1, 2),
                "tasks": [
                    {
                        "title": "完成过滤功能",
                        "role": role.value,
                        "priority": "P1",
                        "dependsOn": [],
                        "acceptance": document.acceptance,
                        "case_ids": [1, 2],
                    },
                    {
                        "title": "检查过滤结果",
                        "role": "test_engineer",
                        "priority": "P1",
                        "dependsOn": [1],
                        "acceptance": document.acceptance,
                        "case_ids": [1, 2],
                    },
                ],
            }
        )
    )
    session = TaskSession(
        DevelopmentTask.model_validate(
            {
                "request_id": uuid4().hex,
                "request": ChatRequest(text="原任务不得重新派发"),
                "source": source,
                "is_evaluation": is_evaluation,
            }
        )
    )
    session.save(
        status=status,
        stop_reason=reason,
        decision=IntentDecision(
            intent="execution",
            summary="演示过滤功能",
            targets=[
                Target(role=role.value, capability=LEGACY_ROLE_CAPABILITIES[role], optional=False)
            ],
        ),
        document=document,
        breakdown=plan,
    )
    return session.task


def _origin(task: DevelopmentTask) -> RepairOrigin:
    return RepairOrigin(
        request_id=task.request_id,
        revision=task.revision,
        case_id=uuid4().hex,
        case_version="a" * 64,
        scope="frontend_preflight",
    )


def test_archived_repair_keeps_origin_and_cannot_resume(repair_db: Path) -> None:
    source = _original()
    origin = _origin(source)
    child = TaskSession(
        DevelopmentTask(
            request_id=repair_task_id(source.request_id),
            request=ChatRequest(text=_GOAL),
            source="manual",
            repair_origin=origin,
            state=TaskState(
                dispatch_runs=(),
                decision=IntentDecision(
                    intent="execution",
                    summary=_GOAL,
                    targets=[
                        Target(role="backend_developer", capability="backend", optional=False)
                    ],
                ),
            ),
        )
    )
    child.save()
    existing = read_repair_task(source.request_id)
    assert existing == child.task and existing.repair_origin == origin
    assert get_decision_actions(existing) == ()
    with pytest.raises(DecisionDeniedError, match="已退役"):
        apply_task_decision(
            existing,
            TaskDecision(
                action="confirm", expected_revision=existing.revision, authorize_execution=True
            ),
        )
    with pytest.raises(TaskConflictError, match="已退役"):
        reserve_repair_task(origin, _GOAL)
    assert set(list_development_task_ids()) == {source.request_id, child.request_id}
    assert read_task_snapshot(child.request_id) == existing
