"""从历史快照解码改派记录，并确认退役入口不能继续改派。"""

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from test_development import _BACKEND_TASK, _DOCUMENT, _completed, _decision, _development_plan

from workbench.agents import Role
from workbench.workflow.entry import ChatRequest, resume_development
from workbench.workflow.intent import ExecutionReport, TaskBreakdown
from workbench.workflow.intent.intent_recognition import IntentDecision
from workbench.workflow.intent.task_state import PlanRework
from workbench.workflow.intent.work_plan import RequirementAnalysis
from workbench.workflow.task_store import DevelopmentTask, TaskSession, read_task_snapshot


def test_saved_plan_rework_stays_readable_when_resume_is_retired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "tasks.sqlite3"
    monkeypatch.setattr("workbench.workflow.task_store._get_task_path", lambda: path)
    original = TaskBreakdown.model_validate_json(
        _development_plan(
            _BACKEND_TASK, {**_BACKEND_TASK, "title": "旧前端规划", "role": Role.FRONTEND_DEVELOPER}
        )
    )
    revised = TaskBreakdown.model_validate_json(
        _development_plan(_BACKEND_TASK, {**_BACKEND_TASK, "title": "变更接口验证"})
    )
    rework = PlanRework(original=original, completed_ids=(1,), unsupported_ids=(2,))
    request_id = "a" * 32
    session = TaskSession(
        DevelopmentTask(request_id=request_id, request=ChatRequest(text="已保存任务"))
    )
    session.save(
        status="unconfirmed",
        decision=IntentDecision.model_validate_json(
            _decision("execution", Role.BACKEND_DEVELOPER, Role.FRONTEND_DEVELOPER)
        ),
        document=RequirementAnalysis.model_validate_json(json.dumps(_DOCUMENT)).to_document(),
        breakdown=revised,
        plan_rework=rework,
        reports=(ExecutionReport.model_validate_json(_completed("旧任务已核实完成")),),
    )
    before = read_task_snapshot(request_id)
    assert before and before.state.plan_rework == rework
    assert before.state.breakdown == revised and before.state.completed_ids == (1,)
    with patch("workbench.models.codex_model.CodexChatModel._generate") as model:
        result = resume_development(request_id, expected_revision=before.revision, execute=True)
    assert result.status == "unavailable"
    model.assert_not_called()
    assert read_task_snapshot(request_id) == before
