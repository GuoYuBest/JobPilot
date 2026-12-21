"""仅用虚构的评测请求检查问题时间线与取证边界。"""

from datetime import UTC, datetime

import pytest
from test_capture_feedback import completed_state as completed_state

from workbench.agents import Role
from workbench.evaluation.issue_records import Timeline
from workbench.evaluation.issue_timeline import build_timeline
from workbench.monitor.backend.monitor_events import MonitorEvent
from workbench.workflow.chat_request import ChatRequest
from workbench.workflow.intent import ExecutionReport
from workbench.workflow.intent.task_state import TaskState
from workbench.workflow.task_store import DevelopmentTask

_RID = "a" * 32
_BUILD = "5" * 16
_DEV = Role.BACKEND_DEVELOPER


def _task(state: TaskState | None = None) -> DevelopmentTask:
    return DevelopmentTask(
        request_id=_RID,
        request=ChatRequest(text="excluded-prompt"),
        is_evaluation=True,
        state=state or TaskState(dispatch_runs=()),
    )


def _event(event: str, **fields: object) -> MonitorEvent:
    return MonitorEvent.model_validate(
        {
            "event": event,
            "level": "INFO",
            "request_id": _RID,
            "timestamp": datetime(2026, 1, 1, tzinfo=UTC),
            "raw": "excluded-output",
            **fields,
        }
    )


_START = _event("request.started", build_id=_BUILD)
_END = _event("request.finished", status="routed")


def test_selection_failure_reason_survives_without_tool_attribution() -> None:
    legacy = _event("material.read", status="failed")
    current = _event("material.read", status="failed", failure_reason="JSON 格式错误")
    result = build_timeline(_task(), [_START, legacy, current, _END], _BUILD)
    assert not result.gaps
    old, new, _ = result.events
    assert old.reason is None
    assert new.reason == "JSON 格式错误" and new.tool is None and new.event == "material.read"


def test_repeated_failures_and_rereads_preserve_order(completed_state: TaskState) -> None:
    run = completed_state.dispatch_runs[5]
    meta = {"agent_call_id": run.agent_call_id, "role": run.role}
    failure = _event(
        "tool.failed",
        **meta,
        tool="dynamic_tool_call",
        tool_name="run_tests",
        item_id="item_1",
        failure_reason="测试未通过",
    )
    reread = _event("material.reread", **meta, after_tokens=25)
    events = [
        _START,
        _event("tool.failed", request_id="b" * 32),
        _event("tool.completed", **meta, tool="dynamic_tool_call", tool_name="read_batch"),
        failure,
        _event("tool.completed", **meta, tool="file_change"),
        _event("tool.completed", **meta, tool="dynamic_tool_call", tool_name="verify_python"),
        reread,
        reread,
        _event("material.diff_reread", **meta, after_tokens=19),
        _event("retrieval.reread", **meta),
        _event("execution.invalid", **meta),
        _END,
    ]
    result = build_timeline(_task(completed_state), iter(events), _BUILD)
    assert not result.gaps
    assert [obs.event for obs in result.events] == [e.event for e in events[3:]]
    first = result.events[0]
    assert first.item_id == "item_1" and first.reason == "测试未通过" and first.tool == "run_tests"
    assert (
        first.agent_call_id == run.agent_call_id
        and first.role == _DEV.value
        and first.phase == "repair"
    )
    assert [o.after_tokens for o in result.events[3:6]] == [25, 25, 19]
    payload = result.model_dump_json()
    assert all(
        s not in payload
        for s in ("excluded-prompt", "excluded-output", "private-model", "reuse_review")
    )


def test_snapshot_keeps_defects_and_repairs_without_log(completed_state: TaskState) -> None:
    timeline = build_timeline(_task(completed_state), [], _BUILD)
    assert timeline.gaps == ("missing_log",)
    assert [(f.source, f.task_id, f.batch) for f in timeline.findings] == [
        ("test", 2, 1),
        ("repair", 2, 1),
        ("review", 2, 2),
        ("review", 1, 2),
        ("review", 2, 2),
        ("repair", 1, 2),
        ("repair", 2, 2),
    ]
    assert timeline.findings[0].message == "private-bug-0"
    assert timeline.findings[0].evidence == "private-proof-0"
    fix = timeline.findings[1]
    assert fix.message == "private-fix" and fix.evidence == "private-cause" and fix.locations


def test_no_matching_receipt_does_not_erase_prior_defects(completed_state: TaskState) -> None:
    prior = completed_state.batches[-1].model_copy(update={"fixes": ()})
    state = TaskState.model_validate(
        {
            **completed_state.model_dump(),
            "status": "unconfirmed",
            "stop_reason": "invalid_receipt",
            "batches": (completed_state.batches[0], prior),
            "repair_rounds": 1,
            "dispatch_runs": completed_state.dispatch_runs[:9],
            "reports": completed_state.reports[:2],
            "review": None,
        }
    )
    assert not state.receipt_runs()
    timeline = build_timeline(_task(state), [_START, _event("execution.invalid")], _BUILD)
    assert [f.source for f in timeline.findings] == ["test", "repair", "review", "review", "review"]
    assert timeline.gaps == ("missing_end",)


def test_failed_development_stores_only_message(completed_state: TaskState) -> None:
    failure = ExecutionReport(
        status="failed", message="模拟自测失败", handoff=None, reuse_review=None
    )
    state = TaskState(
        status="failed",
        stop_reason="agent_error",
        decision=completed_state.decision,
        document=completed_state.document,
        breakdown=completed_state.breakdown,
        dispatch_runs=completed_state.dispatch_runs[:3],
        reports=(failure,),
    )
    result = build_timeline(_task(state), [_START, _event("model.failed"), _END], _BUILD)
    assert result.events[0].event == "model.failed"
    assert result.findings[0].message == failure.message
    assert result.findings[0].source == "failure" and result.findings[0].task_id == 1


def test_non_evaluation_and_mismatched_build_or_role_rejected(completed_state: TaskState) -> None:
    task = _task(completed_state)
    with pytest.raises(ValueError, match="评测任务"):
        build_timeline(task.model_copy(update={"is_evaluation": False}), [], _BUILD)
    with pytest.raises(ValueError, match="版本"):
        build_timeline(task, [_START], "f" * 16)
    wrong = _event(
        "agent.defects",
        agent_call_id=completed_state.dispatch_runs[5].agent_call_id,
        role=Role.TEST_ENGINEER,
    )
    with pytest.raises(ValueError, match="角色"):
        build_timeline(task, [_START, wrong, _END], _BUILD)


def test_clean_and_incomplete_streams_distinguished() -> None:
    assert (
        build_timeline(
            _task(),
            [None, _START, _event("tool.completed", tool="file_change"), _END, None],
            _BUILD,
        )
        == Timeline()
    )
    assert build_timeline(_task(), [_END], _BUILD).gaps == ("missing_start",)
    assert build_timeline(_task(), [_START, None, _END], _BUILD).gaps == ("damaged_log",)
    assert build_timeline(_task(), [_event("request.started"), _END], None).gaps == (
        "missing_build",
    )


def test_resume_and_unknown_phase() -> None:
    events = [
        _START,
        _event("request.paused", status="blocked"),
        _event("request.resumed"),
        _event("model.failed", role=_DEV),
        _END,
    ]
    result = build_timeline(_task(), events, _BUILD)
    assert [o.event for o in result.events] == [e.event for e in events[1:]]
    assert result.gaps == ("unmatched_call",)
    assert result.events[-2].phase is None


def test_pause_only_completes_the_waiting_snapshot() -> None:
    waiting = TaskState(status="waiting_confirmation", question="模拟澄清", dispatch_runs=())
    log = [_START, _event("request.paused", status="clarify")]
    result = build_timeline(_task(waiting), log, _BUILD)
    assert not result.gaps and result.events[0].event == "request.paused"
    assert build_timeline(_task(), log, _BUILD).gaps == ("missing_end",)


def test_interrupted_report_is_not_a_confirmed_finding() -> None:
    state = TaskState(
        status="unconfirmed",
        stop_reason="monitor_interrupted",
        dispatch_runs=(),
        interrupted_report=ExecutionReport(
            status="failed", message="未签收", handoff=None, reuse_review=None
        ),
    )
    result = build_timeline(_task(state), [_START, _END], _BUILD)
    assert result.gaps == ("interrupted_report",) and not result.findings
