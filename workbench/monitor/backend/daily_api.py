"""只读展示本工作区的开发任务及可核对的监测用量。"""

import logging
import sqlite3
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, Field

from workbench.agents import Role
from workbench.evaluation.evaluation import Measurements, RequestScore, measure
from workbench.workflow.delivery import EvidenceGap, delivery_gap
from workbench.workflow.desktop_delivery import DesktopDelivery, DesktopTask, read_desktop_activity
from workbench.workflow.intent.intent_router import match_roles
from workbench.workflow.intent.task_state import TaskPhase, TaskStatus
from workbench.workflow.intent.work_plan import DEVELOPERS
from workbench.workflow.task_store import (
    TASK_ID_PATTERN,
    DevelopmentTask,
    read_classified_task_snapshots,
)

from .event_feed import iter_history
from .monitor_events import MonitorEvent

DAILY_PATH = "/api/daily"
DAILY_ACTIVITY_TYPE = "application/vnd.jobpilot.daily+json"
_logger = logging.getLogger("uvicorn.monitor")
type _Call = tuple[Role | None, str | None]


class DailyUsage(Measurements):
    started: AwareDatetime
    elapsed_ms: float | None
    input_tokens: int | None
    cached_input_tokens: int | None
    output_tokens: int | None
    tool_failures: int


class DailyTask(Measurements):
    request_id: str = Field(pattern=f"^{TASK_ID_PATTERN}$")
    summary: str | None = Field(min_length=1, max_length=240)
    status: TaskStatus
    phase: TaskPhase
    revision: int
    repair_rounds: int
    evidence: Literal["confirmed", "pending"] | EvidenceGap
    commit_id: str | None
    usage: DailyUsage | None = None


class DesktopStatus(Measurements):
    skipped: int = 0
    unavailable: bool = False


class DesktopReport(DesktopStatus):
    items: list[DesktopDelivery] = Field(default_factory=list)
    tasks: list[DesktopTask] = Field(default_factory=list, exclude_if=lambda tasks: not tasks)


class DailyStatus(Measurements):
    skipped: int
    legacy_missing_dispatch: int = Field(default=0, ge=0, exclude_if=lambda value: value == 0)
    log_incomplete: bool = False


class DailyReport(DailyStatus):
    items: list[DailyTask]
    desktop: DesktopReport | None = Field(default=None, exclude_if=lambda value: value is None)


class DailyActivity(Measurements):
    source: Literal["workbench", "desktop"]
    id: str
    status: TaskStatus | Literal["confirmed", "desktop-started", "desktop-delivered"]
    summary: str | None
    started_at: AwareDatetime | None
    elapsed_ms: float | None
    commit_id: str | None
    usage: DailyUsage | None
    record: DailyTask | DesktopTask | DesktopDelivery


class DailyActivityReport(DailyStatus):
    activity: list[DailyActivity]
    desktop: DesktopStatus | None = Field(default=None, exclude_if=lambda value: value is None)


def project_daily_activity(report: DailyReport) -> DailyActivityReport:
    desktop = report.desktop
    activity = [
        DailyActivity(
            source="workbench",
            id=task.request_id,
            status="confirmed" if task.evidence == "confirmed" else task.status,
            summary=task.summary,
            started_at=task.usage.started if task.usage else None,
            elapsed_ms=task.usage.elapsed_ms if task.usage else None,
            commit_id=task.commit_id,
            usage=task.usage,
            record=task,
        )
        for task in report.items
    ]
    if desktop:
        activity.extend(
            DailyActivity(
                source="desktop",
                id=task.task_id,
                status=(
                    "desktop-started"
                    if task.status == "started"
                    else "desktop-delivered"
                    if task.status == "completed"
                    else task.status
                ),
                summary=task.summary,
                started_at=task.started_at,
                elapsed_ms=task.elapsed_ms,
                commit_id=task.delivery.commit_id if task.delivery else None,
                usage=None,
                record=task,
            )
            for task in desktop.tasks
        )
        activity.extend(
            DailyActivity(
                source="desktop",
                id=delivery.commit_id,
                status="desktop-delivered",
                summary=delivery.summary,
                started_at=None,
                elapsed_ms=None,
                commit_id=delivery.commit_id,
                usage=None,
                record=delivery,
            )
            for delivery in desktop.items
        )
    activity.sort(
        key=lambda row: (
            row.record.recorded_at.timestamp()
            if isinstance(row.record, DesktopDelivery)
            else row.started_at.timestamp()
            if row.started_at
            else float("-inf"),
            row.source == "desktop",
        ),
        reverse=True,
    )
    return DailyActivityReport(
        activity=activity,
        skipped=report.skipped,
        legacy_missing_dispatch=report.legacy_missing_dispatch,
        log_incomplete=report.log_incomplete,
        desktop=DesktopStatus(skipped=desktop.skipped, unavailable=desktop.unavailable)
        if desktop
        else None,
    )


def _read_desktop_report() -> DesktopReport | None:
    try:
        items, tasks, skipped = read_desktop_activity()
    except (OSError, sqlite3.Error) as error:
        _logger.warning("桌面交付登记不可用 | type=%s", type(error).__name__)
        return DesktopReport(unavailable=True)
    if not (items or tasks or skipped):
        return None
    return DesktopReport(items=items, tasks=tasks, skipped=skipped)


def describe_daily_task(task: DevelopmentTask) -> DailyTask | None:
    state = task.state
    if (
        task.is_evaluation
        or not state.decision
        or not DEVELOPERS.intersection(match_roles(state.decision))
    ):
        return None
    return DailyTask(
        request_id=task.request_id,
        summary=task.summary[:240] if task.summary else None,
        status=state.status,
        phase=state.phase,
        revision=task.revision,
        repair_rounds=state.repair_rounds,
        evidence="confirmed" if task.delivery else delivery_gap(state) or "pending",
        commit_id=task.delivery.commit_id if task.delivery else None,
    )


def _add(total: int | None, value: int | None) -> int | None:
    if total is None or value is None or total + value > 2**53 - 1:
        return None
    return total + value


@dataclass
class DailyTokens:
    """measure 只保留已上报的合计。分项另核对调度记录、各调用轮次及字段缺报。"""

    scheduled: list[_Call]
    is_cancelled: bool = False
    cancelled_at: datetime | None = None
    calls: list[_Call] = field(default_factory=list)
    pending: Counter[_Call] = field(default_factory=Counter)
    incomplete: bool = False
    inputs: int | None = 0
    cached: int | None = 0
    outputs: int | None = 0

    @classmethod
    def for_task(cls, task: DevelopmentTask) -> "DailyTokens":
        return cls(
            [(run.role, run.agent_call_id) for run in task.state.dispatch_runs],
            is_cancelled=task.state.status == "cancelled",
        )

    def observe(self, event: MonitorEvent) -> None:
        key = (event.role, event.agent_call_id)
        if event.event == "request.cancelled" and self.is_cancelled:
            self.cancelled_at = event.timestamp
        if event.event == "agent.started":
            self.calls.append(key)
        elif event.event == "turn.started":
            self.pending[key] += 1
        elif event.event == "turn.failed":
            self.incomplete = True
        elif event.event == "turn.completed":
            if self.pending[key] <= 0:
                self.incomplete = True
            self.pending[key] -= 1
            self.inputs = _add(self.inputs, event.input_tokens)
            self.outputs = _add(self.outputs, event.output_tokens)
            self.cached = _add(self.cached, event.cached_input_tokens)
            if (event.cached_input_tokens or 0) > (event.input_tokens or 0):
                self.cached = None

    def usage(self, score: RequestScore) -> DailyUsage:
        complete = (
            not self.incomplete
            and self.calls == self.scheduled
            and all(call for _, call in self.scheduled)
            and set(self.pending) == {*self.scheduled, (None, None)}
            and not any(self.pending.values())
            and any(role.role == "intent" and role.calls for role in score.roles)
            and all(role.turns >= role.calls for role in score.roles)
        )
        elapsed_ms = score.elapsed_ms
        if (
            elapsed_ms is None
            and self.cancelled_at is not None
            and self.cancelled_at >= score.started
        ):
            elapsed_ms = (self.cancelled_at - score.started).total_seconds() * 1000
        return DailyUsage(
            started=score.started,
            elapsed_ms=elapsed_ms,
            input_tokens=self.inputs if complete else None,
            cached_input_tokens=self.cached if complete and self.inputs is not None else None,
            output_tokens=self.outputs if complete else None,
            tool_failures=sum(tool.failed for tool in score.tools),
        )


def _history(directory: Path, tokens: dict[str, DailyTokens]) -> Iterator[MonitorEvent | None]:
    for event in iter_history(directory):
        if event is None:
            yield None
        elif event.request_id in tokens:
            tokens[event.request_id].observe(event)
            yield event


def read_daily(directory: Path) -> DailyReport:
    report = DailyReport(items=[], skipped=0, desktop=_read_desktop_report())
    tokens: dict[str, DailyTokens] = {}
    for task in read_classified_task_snapshots():
        if not isinstance(task, DevelopmentTask):
            report.skipped += 1
            if task == "legacy_missing_dispatch":
                report.legacy_missing_dispatch += 1
            continue
        if (item := describe_daily_task(task)) is None:
            continue
        report.items.append(item)
        tokens[task.request_id] = DailyTokens.for_task(task)
    if not tokens:
        return report
    try:
        scores, invalid, fragments = measure(_history(directory, tokens))
    except (OSError, ValueError, OverflowError) as error:
        _logger.warning("日常开发日志不可用 | type=%s", type(error).__name__)
        report.log_incomplete = True
        return report
    usage = {score.request_id: tokens[score.request_id].usage(score) for score in scores}
    report.log_incomplete = bool(invalid or fragments)
    for item in report.items:
        item.usage = usage.get(item.request_id)
        if item.usage is None or None in (
            item.usage.elapsed_ms,
            item.usage.input_tokens,
            item.usage.cached_input_tokens,
            item.usage.output_tokens,
        ):
            report.log_incomplete = True
    return report
