"""按单条开发任务关联已核实的用量、辅助记录和交付证据。"""

import logging
from collections import Counter
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, Field

from workbench.agents import Role
from workbench.agents.role_agents import RolePhase
from workbench.evaluation.evaluation import Measurements, ToolObservation, measure
from workbench.logger import AgentCallId
from workbench.workflow.intent.dispatch import DispatchRun
from workbench.workflow.intent.task_state import StopReason, TaskState
from workbench.workflow.intent.work_plan import IndependentTestReport
from workbench.workflow.task_store import DevelopmentTask, read_task_snapshot

from .daily_api import DailyTask, DailyTokens, describe_daily_task
from .daily_assist import DailyAssistance, read_assistance
from .event_feed import iter_history
from .monitor_events import Counter as TokenCount
from .monitor_events import MonitorEvent
from .task_api import public_dispatch_run

_logger = logging.getLogger("uvicorn.monitor")
type _CallKey = tuple[Role | None, str | None]


class DailyCall(Measurements):
    run: DispatchRun | None
    role: Role | None
    elapsed_ms: float | None = None
    input_tokens: TokenCount | None = None
    cached_input_tokens: TokenCount | None = None
    output_tokens: TokenCount | None = None
    first_input_tokens: TokenCount | None = None
    first_cached_input_tokens: TokenCount | None = None
    responses: TokenCount | None = None


class DailyTool(Measurements):
    name: str
    role: Role | None
    agent_call_id: AgentCallId | None
    phase: RolePhase | Literal["intent"] | None
    success: int = 0
    failed: int = 0
    pending: int = 0
    elapsed_ms: float | None = 0
    reasons: dict[str, int] = Field(default_factory=dict)


class DailyCheck(Measurements):
    kind: Literal["development", "test", "repair", "review"]
    task_id: int | None
    status: Literal["completed", "failed", "blocked", "defects"]
    round: int
    verified_tests: int | None
    frontend_passed: bool | None


class DailyCaseLink(Measurements):
    case_id: int = Field(gt=0)
    development_ids: tuple[int, ...]
    test_ids: tuple[int, ...]


class DailyAcceptance(Measurements):
    checks: list[DailyCheck]
    checked_ids: tuple[int, ...]
    confirmed_at: AwareDatetime | None
    criteria_count: int | None
    changed_count: int | None
    case_links: tuple[DailyCaseLink, ...] = Field(default=(), exclude_if=lambda value: not value)


class DailyDetail(Measurements):
    task: DailyTask
    log_incomplete: bool
    stop_reason: StopReason | None
    calls: list[DailyCall]
    tools: list[DailyTool]
    assistance: DailyAssistance
    acceptance: DailyAcceptance
    plan_issue: str | None = Field(default=None, exclude_if=lambda value: value is None)
    current_task_id: int | None = Field(default=None, gt=0, exclude_if=lambda value: value is None)


def _read_plan_issue(task: DevelopmentTask, events: Sequence[MonitorEvent]) -> str | None:
    state = task.state
    if state.stop_reason != "invalid_receipt" or state.phase not in ("document", "breakdown"):
        return None
    issue = None
    for event in events:
        if event.event in ("request.started", "request.confirmed", "request.resumed"):
            issue = None
        elif event.event == "agent.plan.failed":
            issue = event.plan_issue if event.role is Role.PROJECT_MANAGER else None
    return issue


def _case_links(state: TaskState) -> tuple[DailyCaseLink, ...]:
    document = state.document
    plan = state.breakdown
    if document is None or plan is None:
        return ()
    return tuple(
        DailyCaseLink(
            case_id=case,
            development_ids=tuple(
                number for number in plan.developer_ids if case in plan.tasks[number - 1].case_ids
            ),
            test_ids=tuple(
                number for number in plan.test_ids if case in plan.tasks[number - 1].case_ids
            ),
        )
        for case in document.case_ids
    )


def _acceptance(task: DevelopmentTask) -> DailyAcceptance:
    state = task.state
    checks: list[DailyCheck] = []
    runs = state.receipt_runs(include_interrupted_prefix=True)
    paired = iter(runs)
    round_number = 0
    for number, report in state.saved_reports():
        run = next(paired, None)
        proof = run.proof if run and run.proof and run.proof.is_confirmed else None
        kind: Literal["development", "test", "repair", "review"]
        if isinstance(report, IndependentTestReport):
            kind = "test"
        elif number is None:
            kind = "review"
        else:
            kind = "repair" if round_number else "development"
        checks.append(
            DailyCheck(
                kind=kind,
                task_id=number,
                status=report.status,
                round=round_number,
                verified_tests=proof.tests_passed if proof and proof.has_verified else None,
                frontend_passed=proof.frontend_passed if proof else None,
            )
        )
        if report.status == "defects":
            round_number += 1
    count: int | None = None
    if state.breakdown and state.breakdown.developer_ids:
        development_proofs = {
            run.task_id: run.proof for run in runs if run.phase in ("task", "repair")
        }
        paths: set[str] = set()
        for number in state.breakdown.developer_ids:
            evidence = development_proofs.get(number)
            if (
                not evidence
                or not evidence.is_confirmed
                or (evidence.changes and not evidence.changed_paths)
            ):
                break
            paths.update(evidence.changed_paths)
        else:
            count = len(paths)
    document = state.document
    return DailyAcceptance(
        checks=checks,
        checked_ids=task.delivery.checked_ids if task.delivery else (),
        confirmed_at=task.delivery.confirmed_at if task.delivery else None,
        criteria_count=len(document.cases) if document and document.cases else None,
        changed_count=count,
        case_links=_case_links(state),
    )


def _call_detail(
    key: _CallKey, run: DispatchRun | None, events: list[MonitorEvent] | None
) -> DailyCall:
    row = DailyCall(run=public_dispatch_run(run) if run else None, role=key[0])
    if not events:
        return row
    started = "intent.started" if key == (None, None) else "agent.started"
    starts = [index for index, event in enumerate(events) if event.event == started]
    if len(starts) != 1:
        return row
    start = starts[0]
    chains = [
        index
        for index, event in enumerate(events)
        if event.event in ("chain.completed", "chain.failed")
    ]
    if len(chains) == 1 and chains[0] > start:
        row.elapsed_ms = events[chains[0]].elapsed_ms
    turn_indices = [index for index, event in enumerate(events) if event.event.startswith("turn.")]
    if not turn_indices or turn_indices[0] <= start:
        return row
    turns = [events[index] for index in turn_indices]
    if [e.event for e in turns] != ["turn.started", "turn.completed"] * (len(turns) // 2):
        return row
    completed = turns[1::2]
    if len(completed) > 1:
        row.input_tokens = _complete_sum([e.input_tokens for e in completed])
        row.cached_input_tokens = _complete_sum(
            [
                e.cached_input_tokens
                if e.input_tokens is not None
                and e.cached_input_tokens is not None
                and e.cached_input_tokens <= e.input_tokens
                else None
                for e in completed
            ]
        )
        row.output_tokens = _complete_sum([e.output_tokens for e in completed])
        return row
    result = turns[-1]
    row.input_tokens = result.input_tokens
    row.output_tokens = result.output_tokens
    if (
        row.input_tokens is not None
        and result.cached_input_tokens is not None
        and result.cached_input_tokens <= row.input_tokens
    ):
        row.cached_input_tokens = result.cached_input_tokens
    if (
        row.cached_input_tokens is not None
        and row.input_tokens is not None
        and row.output_tokens is not None
        and result.first_input_tokens is not None
        and result.first_cached_input_tokens is not None
        and result.responses
        and result.first_cached_input_tokens <= row.cached_input_tokens
        and 0
        <= result.first_input_tokens - result.first_cached_input_tokens
        <= row.input_tokens - row.cached_input_tokens
        and (
            result.responses > 1
            or (
                result.first_input_tokens == row.input_tokens
                and result.first_cached_input_tokens == row.cached_input_tokens
            )
        )
    ):
        row.first_input_tokens = result.first_input_tokens
        row.first_cached_input_tokens = result.first_cached_input_tokens
        row.responses = result.responses
    return row


def _complete_sum(values: list[int | None]) -> int | None:
    if None in values:
        return None
    total = sum(v for v in values if v is not None)
    return total if total <= 2**53 - 1 else None


def _call_details(task: DevelopmentTask, events: list[MonitorEvent]) -> list[DailyCall]:
    runs = task.state.dispatch_runs
    counts: Counter[_CallKey] = Counter((run.role, run.agent_call_id) for run in runs)
    grouped: dict[_CallKey, list[MonitorEvent]] = {}
    for event in events:
        key = (event.role, event.agent_call_id)
        if key == (None, None) or (event.agent_call_id is not None and counts[key] == 1):
            grouped.setdefault(key, []).append(event)
    calls = [_call_detail((None, None), None, grouped.get((None, None)))]
    calls.extend(
        _call_detail((run.role, run.agent_call_id), run, grouped.get((run.role, run.agent_call_id)))
        for run in runs
    )
    return calls


def _tool_duration(tool: ToolObservation) -> float | None:
    if tool.status == "pending":
        return None
    if tool.event.elapsed_ms is not None:
        return tool.event.elapsed_ms
    if tool.opened and tool.event.item_id is not None:
        elapsed = (tool.event.timestamp - tool.opened.timestamp).total_seconds() * 1000
        return elapsed if elapsed >= 0 else None
    return None


def _add_tool(
    groups: dict[tuple[_CallKey, str], DailyTool],
    phases: dict[_CallKey, RolePhase],
    tool: ToolObservation,
) -> None:
    event = tool.event
    key = (event.role, event.agent_call_id)
    group_key = (key, tool.name)
    if group_key not in groups:
        groups[group_key] = DailyTool(
            name=tool.name,
            role=event.role,
            agent_call_id=event.agent_call_id,
            phase="intent" if key == (None, None) else phases.get(key),
        )
    group = groups[group_key]
    if tool.status == "success":
        group.success += 1
    elif tool.status == "failed":
        group.failed += 1
        reason = event.failure_reason or "原因未识别"
        group.reasons[reason] = group.reasons.get(reason, 0) + 1
    else:
        group.pending += 1
    elapsed = _tool_duration(tool)
    group.elapsed_ms = (
        group.elapsed_ms + elapsed if group.elapsed_ms is not None and elapsed is not None else None
    )


def _read_log(
    directory: Path, task: DevelopmentTask, item: DailyTask
) -> tuple[list[MonitorEvent], list[DailyTool], bool]:
    runs = task.state.dispatch_runs
    tokens = DailyTokens.for_task(task)
    counts = Counter((run.role, run.agent_call_id) for run in runs)
    phases: dict[_CallKey, RolePhase] = {
        (run.role, run.agent_call_id): run.phase
        for run in runs
        if run.agent_call_id is not None and counts[(run.role, run.agent_call_id)] == 1
    }
    events: list[MonitorEvent] = []
    groups: dict[tuple[_CallKey, str], DailyTool] = {}

    def history() -> Iterator[MonitorEvent | None]:
        for event in iter_history(directory):
            if event is None:
                yield None
            elif event.request_id == task.request_id:
                events.append(event)
                tokens.observe(event)
                yield event

    try:
        scores, invalid, fragments = measure(
            history(), observe_tool=lambda tool: _add_tool(groups, phases, tool)
        )
    except (OSError, ValueError, OverflowError) as error:
        _logger.warning("日常开发详情日志不可用 | type=%s", type(error).__name__)
        return [], [], True
    if not scores:
        # 有开始事件仍无法聚合时，保留对重复或错序日志的保护。
        if any(event.event == "request.started" for event in events):
            return [], [], True
        return [event for event in events if event.agent_call_id is not None], [], True
    item.usage = usage = tokens.usage(scores[0])
    incomplete = (
        bool(invalid or fragments)
        or None
        in (usage.elapsed_ms, usage.input_tokens, usage.cached_input_tokens, usage.output_tokens)
        or any(group.pending for group in groups.values())
    )
    return events, list(groups.values()), incomplete


def read_daily_detail(directory: Path, request_id: str) -> DailyDetail | None:
    task = read_task_snapshot(request_id)
    if task is None or (item := describe_daily_task(task)) is None:
        return None
    events, tools, incomplete = _read_log(directory, task, item)
    state = task.state
    return DailyDetail(
        task=item,
        log_incomplete=incomplete,
        stop_reason=state.stop_reason
        or ("unknown_result" if state.status in ("unconfirmed", "cancel_requested") else None),
        calls=_call_details(task, events),
        tools=tools,
        assistance=read_assistance(task, events if item.usage is not None else []),
        acceptance=_acceptance(task),
        plan_issue=_read_plan_issue(task, events if item.usage is not None else []),
        current_task_id=state.task_id
        if state.status in ("blocked", "failed", "unconfirmed")
        else None,
    )
