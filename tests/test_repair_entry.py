"""核对已退役的关联修复入口和旧案例预览。"""

import json
from pathlib import Path
from typing import Any
from unittest.mock import Mock
from uuid import uuid4

import pytest
from test_development import _BACKEND_TASK, _CASES, _DOCUMENT, _decision, _development_plan
from test_development import cli as cli

from backend.config import get_development_settings
from workbench.agents import Role
from workbench.capture import sample_store
from workbench.workflow import repair_entry
from workbench.workflow.entry import ChatRequest, DevelopmentTask
from workbench.workflow.intent.intent_recognition import IntentDecision
from workbench.workflow.intent.work_plan import RequirementAnalysis, TaskBreakdown
from workbench.workflow.task_decisions import DecisionDeniedError
from workbench.workflow.task_store import TaskSession, list_development_task_ids, read_task_snapshot


@pytest.fixture
def case(
    cli: Mock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[DevelopmentTask, dict[str, Any]]:
    settings = get_development_settings().model_copy(update={"auto_route": False})
    monkeypatch.setattr("backend.config._development", settings)
    monkeypatch.setattr(sample_store, "_get_sample_path", lambda: tmp_path / "samples.db")
    monkeypatch.setattr("workbench.capture.session._revision", lambda: None)
    source = TaskSession(
        DevelopmentTask(
            request_id=uuid4().hex, request=ChatRequest(text="模拟原前端开发"), source="manual"
        )
    )
    source.save(
        status="blocked",
        stop_reason="preflight_unsupported",
        decision=IntentDecision.model_validate_json(
            _decision("execution", Role.FRONTEND_DEVELOPER)
        ),
        document=RequirementAnalysis.model_validate_json(
            json.dumps(
                {
                    **_DOCUMENT,
                    "acceptance": [{**_CASES[0], "requires_preflight": True}, *_CASES[1:]],
                }
            )
        ).to_document(),
        breakdown=TaskBreakdown.model_validate_json(
            _development_plan({**_BACKEND_TASK, "role": "frontend_developer"})
        ),
    )
    evidence: dict[str, Any] = {
        "id": uuid4().hex,
        "version": "a" * 64,
        "request_id": source.request_id,
        "origin": "workbench",
        "status": "pending",
        "repair_assessment": "workbench_blocker",
        "auto_draft": {"evidence": {"event": "capture.preflight_unsupported"}},
        "training_json": "不会用于修复请求",
    }
    monkeypatch.setattr(repair_entry, "process_case", lambda lookup: dict(evidence))
    return source.task, evidence


def test_preview_remains_read_only_and_registration_is_retired(
    case: tuple[DevelopmentTask, dict[str, Any]], cli: Mock
) -> None:
    source, evidence = case
    preview = repair_entry.preview_repair(evidence["id"])
    assert preview["repair"] is None
    with pytest.raises(DecisionDeniedError, match="已退役"):
        repair_entry.create_repair(
            evidence["id"], evidence["version"], source.revision, "frontend_preflight"
        )
    assert list_development_task_ids() == (source.request_id,)
    assert read_task_snapshot(source.request_id) == source
    cli.assert_not_called()
