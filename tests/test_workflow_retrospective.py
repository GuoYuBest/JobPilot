"""已结束工作台任务的复盘、证据隔离和候选边界。"""

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from test_development import (
    _AUDIT,
    _BACKEND_TASK,
    _DOCUMENT,
    _PASSED,
    _completed,
    _decision,
    _development_plan,
)

from backend.config import DevelopmentSettings
from backend.config.settings import ReasoningSettings
from workbench.agents import Role
from workbench.logger.event_labels import MATERIAL_FAILURES
from workbench.models import codex_judge
from workbench.models.codex_workspace import CHILD_MARKER
from workbench.monitor.backend.monitor_events import MonitorEvent
from workbench.workflow import retrospective
from workbench.workflow.chat_request import ChatMessage, ChatRequest
from workbench.workflow.delivery import DeliveryReceipt
from workbench.workflow.intent.task_state import TaskState, TaskStatus
from workbench.workflow.intent.work_plan import RequirementAnalysis
from workbench.workflow.task_store import DevelopmentTask, TaskSession

_ID = "a" * 32
_OTHER = "b" * 32
_PRIVATE = "不发送给复盘角色的原话"


def _task(status: TaskStatus = "failed") -> DevelopmentTask:
    if status == "completed":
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
                    "reports": [json.loads(_completed(_PRIVATE)), json.loads(_PASSED)],
                    "review": json.loads(_AUDIT),
                }
            )
        )
    else:
        state = TaskState(
            status=status,
            dispatch_runs=(),
            question="待确认的事项" if status == "waiting_confirmation" else None,
        )
    return DevelopmentTask(
        request_id=_ID,
        revision=3,
        request=ChatRequest(text=_PRIVATE, history=(ChatMessage(role="user", content=_PRIVATE),)),
        source="chat",
        state=state,
    )


def _event(name: str, *, request_id: str = _ID, **kwargs: Any) -> MonitorEvent:
    return MonitorEvent(
        event=name,
        timestamp=datetime(2026, 12, 26, tzinfo=UTC),
        request_id=request_id,
        level=kwargs.pop("level", "INFO"),
        **kwargs,
    )


def _logs(*events: MonitorEvent | None) -> list[MonitorEvent | None]:
    return [_event("request.started"), *events, _event("request.finished")]


@pytest.fixture(autouse=True)
def _ordinary_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CHILD_MARKER, raising=False)
    monkeypatch.setattr(retrospective, "in_evaluation", lambda: False)
    monkeypatch.setattr(retrospective, "get_debug", lambda: False)
    monkeypatch.setattr(retrospective, "get_verbose", lambda: False)


def _setup(
    monkeypatch: pytest.MonkeyPatch, task: DevelopmentTask, events: Sequence[MonitorEvent | None]
) -> tuple[Mock, Mock]:
    read = Mock(return_value=task)
    ask = Mock()
    monkeypatch.setattr(retrospective, "read_task_snapshot", read)
    monkeypatch.setattr(retrospective, "iter_history", lambda _: iter(events))
    monkeypatch.setattr(retrospective, "_ask_manager", ask)
    return read, ask


def _advice(destination: retrospective.Destination = "engineering") -> retrospective._Advice:
    return retrospective._Advice(
        summary="记录已核实问题，等待对应流程处理。",
        suggestions=(
            retrospective._Suggestion(
                issue_id=1, destination=destination, next_step="核对失败位置。"
            ),
        ),
    )


def test_failed_task_projects_only_its_sanitized_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    task = _task()
    target = _event("tool.failed", level="ERROR", role=Role.BACKEND_DEVELOPER)
    other = _event("tool.failed", level="ERROR", role=Role.TEST_ENGINEER, request_id=_OTHER)
    read, ask = _setup(monkeypatch, task, _logs(target, other, target))
    ask.return_value = _advice()
    result = retrospective.run_retrospective(_ID, expected_revision=3)
    assert result.status == "reviewed" and result.request_id == _ID and result.revision == 3
    assert result.evidence is not None and not result.evidence.partial
    assert [(issue.role, issue.count) for issue in result.evidence.issues] == [
        (Role.BACKEND_DEVELOPER, 2)
    ]
    assert _PRIVATE not in result.model_dump_json() and _OTHER not in result.model_dump_json()
    ask.assert_called_once()
    assert ask.call_args.args[0] == result.evidence
    assert read.call_count == 2 and task.revision == 3


@pytest.mark.parametrize(
    "status", ["ready", "waiting_confirmation", "unconfirmed", "cancel_requested", "completed"]
)
def test_refuses_ongoing_or_undelivered_task(
    monkeypatch: pytest.MonkeyPatch, status: TaskStatus
) -> None:
    _, ask = _setup(monkeypatch, _task(status), [])
    assert retrospective.run_retrospective(_ID).status == "unavailable"
    ask.assert_not_called()


@pytest.mark.parametrize("reason", ["evaluation", "child", "revision", "active"])
def test_refuses_ineligible_call_without_invoking_manager(
    monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    task = _task().model_copy(update={"is_evaluation": reason == "evaluation"})
    events = [_event("request.started"), _event("agent.started")] if reason == "active" else _logs()
    _, ask = _setup(monkeypatch, task, events)
    if reason == "child":
        monkeypatch.setenv(CHILD_MARKER, "1")
    revision = 2 if reason == "revision" else 3
    assert retrospective.run_retrospective(_ID, expected_revision=revision).status == "unavailable"
    ask.assert_not_called()


def test_rag_requires_delivery_and_complete_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    failure = _event("tool.failed", level="ERROR")
    delivery = DeliveryReceipt(revision=2, commit_id="c" * 40, checked_ids=(1, 2))
    delivered = DevelopmentTask.model_validate_json(
        _task("completed").model_copy(update={"delivery": delivery}).model_dump_json()
    )
    _, ask = _setup(monkeypatch, delivered, _logs(failure))
    ask.return_value = _advice("rag_candidate")
    assert retrospective.run_retrospective(_ID).status == "reviewed"
    _, ask = _setup(monkeypatch, delivered, _logs(failure, None))
    ask.return_value = _advice("rag_candidate")
    result = retrospective.run_retrospective(_ID)
    assert result.status == "error" and result.evidence and result.evidence.partial
    _, ask = _setup(monkeypatch, _task(), _logs(failure))
    ask.return_value = _advice("rag_candidate")
    assert retrospective.run_retrospective(_ID).status == "error"


def test_training_candidate_needs_observed_model_answer_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for event, expected in (
        (
            _event("material.read", status="failed", failure_reason=MATERIAL_FAILURES["range"]),
            "reviewed",
        ),
        (
            _event("material.read", status="failed", failure_reason=MATERIAL_FAILURES["service"]),
            "error",
        ),
    ):
        _, ask = _setup(monkeypatch, _task("cancelled"), _logs(event))
        ask.return_value = _advice("training_candidate")
        assert retrospective.run_retrospective(_ID).status == expected


@pytest.mark.parametrize("failure", ["model", "unknown_id", "changed_snapshot"])
def test_keeps_evidence_if_review_is_unconfirmed(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    original = _task("blocked")
    read, ask = _setup(monkeypatch, original, _logs(_event("tool.failed", level="ERROR")))
    ask.return_value = _advice()
    if failure == "model":
        ask.side_effect = RuntimeError(_PRIVATE)
    elif failure == "unknown_id":
        ask.return_value = retrospective._Advice(summary="检查问题。", suggestions=())
    else:
        read.side_effect = (original, original.model_copy(update={"revision": 4}))
    result = retrospective.run_retrospective(_ID)
    assert result.status == "error" and result.advice is None and result.evidence is not None
    assert _PRIVATE not in result.model_dump_json()


@pytest.mark.parametrize("use_planning_model", [False, True])
def test_manager_passes_verified_evidence_and_uses_planning_model(
    monkeypatch: pytest.MonkeyPatch, use_planning_model: bool
) -> None:
    evidence = retrospective._Evidence(
        status="cancelled",
        phase="task",
        commit=None,
        completed_ids=(),
        issues=(),
        partial=False,
    )
    manager = Mock(return_value=json.dumps({"summary": "核对了结案记录。", "suggestions": []}))
    default_model = Mock(return_value="local-default")
    monkeypatch.setattr(retrospective, "request_judgment", manager)
    monkeypatch.setattr(retrospective, "configured_codex_model", default_model)
    settings = DevelopmentSettings(
        reasoning=ReasoningSettings(planning="low", low="planning-model")
        if use_planning_model
        else ReasoningSettings()
    )
    result = retrospective._ask_manager(evidence, settings)
    assert result.suggestions == ()
    manager.assert_called_once()
    prompt = manager.call_args.args[0].to_string()
    assert "工作台项目经理" in prompt
    assert json.loads(prompt.split("已核实的脱敏证据\n", 1)[1]) == evidence.model_dump(mode="json")
    arguments = manager.call_args.kwargs
    assert arguments["settings"] is settings
    assert arguments["model"] == ("planning-model" if use_planning_model else "local-default")
    assert default_model.call_count == (0 if use_planning_model else 1)


@pytest.mark.parametrize("partial", [False, True])
def test_clean_closure_ignores_normal_model_start_and_reports_missing_end(
    monkeypatch: pytest.MonkeyPatch, partial: bool
) -> None:
    terminal = _task("cancelled")
    routine = [_event("codex.requested"), _event("gemma.requested")]
    _, ask = _setup(monkeypatch, terminal, routine if partial else _logs(*routine))
    ask.return_value = retrospective._Advice(summary="现有记录没有上述异常。", suggestions=())
    result = retrospective.run_retrospective(_ID)
    assert result.status == "reviewed" and result.evidence is not None
    assert result.evidence.partial is partial and result.evidence.issues == ()


@pytest.mark.parametrize("unexpected_tool", [False, True])
def test_manager_blocks_inherited_tools_and_keeps_original_sqlite(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    unexpected_tool: bool,
) -> None:
    task_path = tmp_path / "tasks.db"
    monkeypatch.setattr("workbench.workflow.task_store._get_task_path", lambda: task_path)
    monkeypatch.setattr(
        retrospective,
        "get_development_settings",
        lambda: DevelopmentSettings(enabled=True, role_model="readonly-model"),
    )
    monkeypatch.setattr(codex_judge, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(codex_judge, "resolve_codex_cli", lambda _: "codex.exe")
    base = _task().model_copy(update={"revision": 0, "state": TaskState(dispatch_runs=())})
    session = TaskSession(base)
    session.save(status="failed")
    before = task_path.read_bytes()
    monkeypatch.setattr(retrospective, "iter_history", lambda _: iter(_logs()))

    def mock_process(command: list[str], **options: Any) -> None:
        assert command[1:3] == ["exec", "--ephemeral"]
        assert {
            "--ignore-user-config",
            "read-only",
            'web_search="disabled"',
            "mcp_servers={}",
            "shell_tool",
            "hooks",
            "plugins",
            "multi_agent",
            "browser_use",
            "browser_use_external",
        } <= set(command)
        assert not options["shell"] and options["check"]
        assert options["env"][CHILD_MARKER] == "1"
        prompt = options["input"].decode()
        assert _PRIVATE not in prompt and _ID not in prompt
        assert json.loads(prompt.split("已核实的脱敏证据\n", 1)[1])["status"] == "failed"
        folder = Path(options["cwd"])
        schema = Path(command[command.index("--output-schema") + 1])
        contract = json.loads(schema.read_text(encoding="utf-8"))
        assert contract["additionalProperties"] is False
        assert set(contract["required"]) == {"summary", "suggestions"}
        assert list(folder.iterdir()) == [schema]
        reply = Path(command[command.index("--output-last-message") + 1])
        reply.write_text('{"summary":"本次执行未交付。","suggestions":[]}', encoding="utf-8")
        if unexpected_tool:
            options["stdout"].write(
                b'{"type":"item.completed","item":{"type":"command_execution"}}\n'
            )
        options["stdout"].write(b'{"type":"turn.completed","usage":{}}\n')

    runner = Mock(side_effect=mock_process)
    monkeypatch.setattr("workbench.models.codex_judge.subprocess.run", runner)

    result = retrospective.run_retrospective(_ID, expected_revision=session.task.revision)

    assert (
        result.status == ("error" if unexpected_tool else "reviewed") and result.request_id == _ID
    )
    assert (result.advice is None) is unexpected_tool
    runner.assert_called_once()
    assert task_path.read_bytes() == before
