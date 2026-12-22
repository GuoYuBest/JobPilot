"""关联修复的版本、授权和规划路径，使用隔离任务库及模拟角色。"""

import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from test_development import (
    _BACKEND_TASK,
    _CASES,
    _DOCUMENT,
    _PASSED,
    _assert_permissions,
    _completed,
    _decision,
    _defects,
    _development_plan,
    _set_replies,
)
from test_development import cli as cli

from backend.config import get_development_settings
from workbench.agents import Role
from workbench.monitor.backend.monitor_api import create_app
from workbench.workflow import repair_entry
from workbench.workflow.entry import ChatRequest, DevelopmentTask, decide_development_task
from workbench.workflow.intent.intent_recognition import IntentDecision
from workbench.workflow.intent.work_plan import RequirementAnalysis, TaskBreakdown
from workbench.workflow.task_decisions import DecisionDeniedError, TaskDecision
from workbench.workflow.task_store import (
    TaskConflictError,
    TaskSession,
    list_development_task_ids,
    read_task_snapshot,
)


@pytest.fixture
def case(cli: Mock, monkeypatch: pytest.MonkeyPatch) -> tuple[DevelopmentTask, dict[str, Any]]:
    settings = get_development_settings().model_copy(update={"auto_route": False})
    monkeypatch.setattr("backend.config._development", settings)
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


def _create(source: DevelopmentTask, case: dict[str, Any]) -> tuple[DevelopmentTask, bool]:
    return repair_entry.create_repair(
        case["id"], case["version"], source.revision, "frontend_preflight"
    )


def test_preview_and_confirmed_reservation_create_one_ready_task_without_calling_agent(
    case: tuple[DevelopmentTask, dict[str, Any]], cli: Mock
) -> None:
    source, evidence = case
    record = repair_entry.preview_repair(evidence["id"])
    assert record["repair"] is None and list_development_task_ids() == (source.request_id,)
    initial, created = _create(source, evidence)
    assert created and initial.revision == 1 and initial.state.status == "ready"
    assert initial.repair_origin is not None
    assert initial.repair_origin.case_version == evidence["version"]
    assert initial.state.breakdown is None and initial.state.dispatch_runs == ()
    assert "不会用于修复请求" not in initial.request.text
    assert _create(source, evidence) == (initial, False)
    assert repair_entry.preview_repair(evidence["id"])["repair"] == {
        "request_id": initial.request_id,
        "revision": 1,
        "status": "ready",
        "monitor_url": f"http://127.0.0.1:8765/#request={initial.request_id}",
    }
    assert read_task_snapshot(source.request_id) == source
    cli.assert_not_called()


@pytest.mark.parametrize(
    "changes",
    [
        {"repair_assessment": "evidence_pending"},
        {"repair_assessment": "business_defect"},
        {"status": "dismissed"},
        {"origin": "evaluation"},
        {"auto_draft": None},
        {"auto_draft": {"evidence": {"event": "capture.preflight_unverified"}}},
    ],
)
def test_unverified_or_unrelated_case_never_reserves_repair(
    case: tuple[DevelopmentTask, dict[str, Any]], changes: dict[str, Any], cli: Mock
) -> None:
    source, evidence = case
    evidence.update(changes)
    with pytest.raises(DecisionDeniedError):
        _create(source, evidence)
    assert list_development_task_ids() == (source.request_id,)
    cli.assert_not_called()


def test_create_requires_current_source_and_case_versions(
    case: tuple[DevelopmentTask, dict[str, Any]], cli: Mock
) -> None:
    source, evidence = case
    with pytest.raises(TaskConflictError):
        repair_entry.create_repair(evidence["id"], "b" * 64, source.revision, "frontend_preflight")
    with pytest.raises(TaskConflictError):
        repair_entry.create_repair(
            evidence["id"], evidence["version"], source.revision + 1, "frontend_preflight"
        )
    assert read_task_snapshot(source.request_id) == source
    assert list_development_task_ids() == (source.request_id,)
    cli.assert_not_called()


def test_child_confirmation_is_readonly_first_and_checks_latest_case_even_after_planning(
    case: tuple[DevelopmentTask, dict[str, Any]], cli: Mock
) -> None:
    source, evidence = case
    child, _ = _create(source, evidence)
    with pytest.raises(DecisionDeniedError):
        decide_development_task(
            child,
            TaskDecision(
                action="confirm", expected_revision=child.revision, authorize_execution=True
            ),
        )
    cli.assert_not_called()
    _set_replies(cli, json.dumps(_DOCUMENT), _development_plan(_BACKEND_TASK))
    _, plan_only = decide_development_task(
        child,
        TaskDecision(action="confirm", expected_revision=child.revision, authorize_execution=False),
    )
    assert plan_only is not None
    result = plan_only()
    planned = read_task_snapshot(child.request_id)
    assert planned and planned.state.status == "waiting_confirmation" and planned.state.breakdown
    assert result.status == "clarify" and planned.revision > child.revision
    _assert_permissions(cli, ["read-only", "read-only"])
    evidence["version"] = "b" * 64
    with pytest.raises(TaskConflictError):
        decide_development_task(
            planned,
            TaskDecision(
                action="confirm", expected_revision=planned.revision, authorize_execution=True
            ),
        )
    assert cli.call_count == 2
    assert read_task_snapshot(child.request_id) == planned
    assert read_task_snapshot(source.request_id) == source


def test_cli_create_needs_explicit_confirmation(
    case: tuple[DevelopmentTask, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    source, evidence = case
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "repair_entry",
            "create",
            "--case",
            evidence["id"],
            "--case-version",
            evidence["version"],
            "--source-revision",
            str(source.revision),
            "--scope",
            "frontend_preflight",
        ],
    )
    with pytest.raises(SystemExit, match="2"):
        repair_entry.main()
    assert list_development_task_ids() == (source.request_id,)


def test_case_withdrawn_after_confirmation_blocks_background_dispatch(
    case: tuple[DevelopmentTask, dict[str, Any]], cli: Mock, tmp_path: Path
) -> None:
    source, evidence = case
    child, _ = _create(source, evidence)
    _set_replies(cli, json.dumps(_DOCUMENT), _development_plan(_BACKEND_TASK))
    _, plan_only = decide_development_task(
        child,
        TaskDecision(action="confirm", expected_revision=child.revision, authorize_execution=False),
    )
    assert plan_only is not None and plan_only().status == "clarify"
    planned = read_task_snapshot(child.request_id)
    assert planned and planned.state.breakdown
    _, execute = decide_development_task(
        planned,
        TaskDecision(
            action="confirm", expected_revision=planned.revision, authorize_execution=True
        ),
    )
    assert execute is not None
    evidence["status"] = "dismissed"
    cli.reset_mock()
    result = execute()
    assert result.status == "unavailable" and result.request_id == child.request_id
    cli.assert_not_called()
    stopped = read_task_snapshot(child.request_id)
    assert stopped and stopped.state.reports == () and stopped.state.repair_rounds == 0
    assert read_task_snapshot(source.request_id) == source
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1:8765") as monitor:
        events = monitor.get("/api/events").json()["events"]
    assert any(
        event["request_id"] == child.request_id and event["event"] == "request.repair.blocked"
        for event in events
    )


def test_linked_task_uses_one_shared_three_round_limit_for_test_and_review(
    case: tuple[DevelopmentTask, dict[str, Any]], cli: Mock
) -> None:
    source, evidence = case
    child, _ = _create(source, evidence)
    _set_replies(
        cli,
        json.dumps(_DOCUMENT),
        _development_plan(_BACKEND_TASK),
        _completed("开发完成"),
        _defects(1),
        _completed("修复一"),
        _PASSED,
        _defects(1, review=True),
        _completed("修复二"),
        _defects(1),
        _completed("修复三"),
        _PASSED,
        _defects(1, review=True),
    )
    _, plan_only = decide_development_task(
        child,
        TaskDecision(action="confirm", expected_revision=child.revision, authorize_execution=False),
    )
    assert plan_only is not None and plan_only().status == "clarify"
    planned = read_task_snapshot(child.request_id)
    assert planned and planned.state.breakdown
    _, execute = decide_development_task(
        planned,
        TaskDecision(
            action="confirm", expected_revision=planned.revision, authorize_execution=True
        ),
    )
    assert execute is not None
    result = execute()
    stopped = read_task_snapshot(child.request_id)
    assert result.status == "clarify" and result.request_id == child.request_id
    assert stopped and stopped.state.needs_intervention and stopped.state.repair_rounds == 3
    assert [run.phase for run in stopped.state.dispatch_runs] == [
        "document",
        "breakdown",
        "task",
        "test",
        "repair",
        "test",
        "review",
        "repair",
        "test",
        "repair",
        "test",
        "review",
    ]
    assert _create(source, evidence) == (stopped, False)
    with pytest.raises(TaskConflictError):
        decide_development_task(
            stopped,
            TaskDecision(
                action="confirm", expected_revision=stopped.revision, authorize_execution=True
            ),
        )
    assert cli.call_count == 12
    assert read_task_snapshot(source.request_id) == source
