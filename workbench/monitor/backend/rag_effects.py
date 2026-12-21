"""从本机开发检索回执及既有质量证据生成只读观察统计。"""

import sqlite3
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from statistics import fmean
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from backend.config import get_development_settings
from workbench.agents import Role
from workbench.capture.session import alias
from workbench.evaluation.evaluation import Measurements, RequestScore, measure
from workbench.knowledge import usage
from workbench.workflow.delivery import delivery_gap
from workbench.workflow.task_store import read_task_snapshot

from .event_feed import iter_history
from .gemma_effects import GemmaEffects, read_gemma_effects
from .json_body import parse_unique_json
from .monitor_events import MonitorEvent

type _Key = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
type _Version = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
_DEVELOPERS = (Role.FRONTEND_DEVELOPER, Role.BACKEND_DEVELOPER)


class _Observation(BaseModel):
    model_config = ConfigDict(strict=True, allow_inf_nan=False, hide_input_in_errors=True)
    owner: _Key
    created: float = Field(gt=0)
    versions: dict[_Key, _Version] = Field(max_length=3)
    provided: int = Field(ge=0, le=1)
    result: Literal["completed", "failed"] | None
    selected: _Version | None
    vote: Literal["helpful", "unhelpful", "unused"] | None
    latency_ms: float | None = Field(ge=0, le=2**53 - 1)
    trigger_kind: usage.Trigger | None = None

    @model_validator(mode="after")
    def check_usage(self) -> "_Observation":
        if (
            (self.provided and not self.versions)
            or (self.result is None and bool(self.versions) != bool(self.provided))
            or (self.result and len(self.versions) > 1)
            or (self.vote and (not self.provided or self.result))
            or ((self.vote in ("helpful", "unhelpful")) != bool(self.selected))
            or (self.selected and self.selected not in self.versions.values())
        ):
            raise ValueError("检索回执不一致")
        return self


class Queries(Measurements):
    queries: int
    matched: int
    provided: int
    feedback: int
    adopted: int
    helpful: int
    unhelpful: int
    hit_rate: float | None
    adoption_rate: float | None
    latency_ms: float | None
    timed: int


class Metric(Measurements):
    value: float | None
    n: int


class Tasks(Measurements):
    tasks: int
    first_pass: Metric
    recurrence: Metric
    repairs: Metric
    elapsed_ms: Metric
    tokens: Metric


class Window(Measurements):
    days: int
    gemma: GemmaEffects
    desktop: Queries
    workbench: Queries
    total: Queries
    all: Tasks
    provided: Tasks
    not_provided: Tasks
    unlinked: int


class Effects(Measurements):
    generated_at: datetime
    windows: list[Window]
    invalid: int
    history_unavailable: bool


def _queries(rows: list[_Observation]) -> Queries:
    matched = sum(bool(row.versions) for row in rows)
    feedback = sum(bool(row.vote) for row in rows)
    adopted = sum(bool(row.selected) for row in rows)
    times = [r.latency_ms for r in rows if r.latency_ms is not None]
    return Queries(
        queries=len(rows),
        matched=matched,
        provided=sum(r.provided for r in rows),
        feedback=feedback,
        adopted=adopted,
        helpful=sum(r.vote == "helpful" for r in rows),
        unhelpful=sum(r.vote == "unhelpful" for r in rows),
        hit_rate=matched / len(rows) if rows else None,
        adoption_rate=adopted / feedback if feedback else None,
        latency_ms=fmean(times) if times else None,
        timed=len(times),
    )


@dataclass
class _Trace:
    developers: list[str | None] = field(default_factory=list)
    calls: list[tuple[Role | None, str | None]] = field(default_factory=list)
    turns: Counter[tuple[Role | None, str | None]] = field(default_factory=Counter)
    reported: Counter[tuple[Role | None, str | None]] = field(default_factory=Counter)
    missing_tokens: bool = False
    lost_start: bool = False
    finished: float | None = None

    def observe(self, event: MonitorEvent) -> None:
        key = (event.role, event.agent_call_id)
        if event.event == "agent.started":
            self.calls.append(key)
        elif event.event == "turn.started":
            self.turns[key] += 1
        elif event.event == "turn.completed":
            self.reported[key] += 1
        if event.event == "agent.started" and event.role in _DEVELOPERS:
            call = event.agent_call_id
            self.developers.append(alias(event.request_id + "/" + call) if call else None)
        if event.event in ("agent.defects", "agent.repair.completed") and not self.developers:
            self.lost_start = True
        if event.event == "turn.failed" or (
            event.event == "turn.completed"
            and (event.input_tokens is None or event.output_tokens is None)
        ):
            self.missing_tokens = True
        if event.event == "request.finished":
            self.finished = event.timestamp.timestamp()


@dataclass(frozen=True)
class _Task:
    started: float
    provided: bool
    linked: int
    first_pass: bool | None
    recurrence: bool | None
    repairs: int
    elapsed_ms: float | None
    tokens: int | None


def _task(
    score: RequestScore,
    trace: _Trace,
    receipts: dict[str, _Observation],
    now: float,
    followups: dict[str, list[_Observation]],
) -> _Task | None:
    if (
        score.intent != "execution"
        or score.outcome not in ("verified", "failed", "blocked", "routed")
        or not trace.developers
        or trace.lost_start
        or not trace.finished
        or trace.finished > now
    ):
        return None
    start = score.started.timestamp()
    calls = [c for c in trace.developers if c]
    first = trace.developers[0]
    if not first or first not in receipts or len(calls) != len(set(calls)):
        return None
    linked = [receipts[c] for c in calls if c in receipts]
    linked.extend(row for c in calls if c in receipts for row in followups.get(c, ()))
    # 日志时间向下截断到毫秒，回执为浮点秒。
    if any(not start <= r.created < trace.finished + 0.001 for r in linked):
        return None
    task = read_task_snapshot(score.request_id)
    if not task or task.is_evaluation or task.request_id != score.request_id:
        return None
    state = task.state
    if state.breakdown:
        # 日志中首个可见的开发调用可能是第二个开发项或返修，按宿主回执逐一核对。
        expected = [
            alias(score.request_id + "/" + run.agent_call_id) if run.agent_call_id else None
            for run in state.receipt_runs()
            if run.phase in ("task", "repair") and run.role in _DEVELOPERS
        ]
        if None in expected or expected != trace.developers:
            return None
    if (
        state.status not in ("completed", "failed", "blocked")
        or state.repair_rounds != score.repairs
        or len(state.batches) != score.returns
    ):
        return None
    # 只有同一开发项在后续核验中再次出现相同问题，才能核实一次复发。
    seen: set[tuple[int, str]] = set()
    repeated = False
    for batch in state.batches:
        current = {(d.task_id, d.problem) for d in batch.finding.defects}
        repeated |= bool(current & seen)
        seen.update(current)
    verified = score.outcome == "verified" and delivery_gap(state) is None
    first_pass = score.first_pass if verified or score.returns else None
    recurrence = repeated if score.repairs and (verified or repeated) else None
    # 缺少一整个调用时，可见轮次的开始数与上报数仍会相等。必须核对独立的调度记录。
    scheduled = [(run.role, run.agent_call_id) for run in state.dispatch_runs]
    complete = (
        not trace.missing_tokens
        and bool(scheduled)
        and scheduled == trace.calls
        and all(call for _, call in scheduled)
        and trace.turns == trace.reported
        and set(trace.turns) == {*scheduled, (None, None)}
        and any(role.role == "intent" and role.calls for role in score.roles)
        and all(role.turns == role.reported and role.turns >= role.calls for role in score.roles)
    )
    return _Task(
        start,
        bool(receipts[first].provided),
        len(linked),
        first_pass,
        recurrence,
        score.repairs,
        score.elapsed_ms,
        score.tokens if complete else None,
    )


def _history(directory: Path, rows: list[_Observation], now: float) -> tuple[list[_Task], int]:
    # 历史回执已有调用摘要。仅在内存中用日志复算，不引入明文标识或新关联表。
    # 只有调用前的回执可决定首次提供分组。遇错时同一角色可以另有检索。
    initial = [r for r in rows if r.result and r.trigger_kind != "failure"]
    counts = Counter(r.owner for r in initial)
    receipts = {r.owner: r for r in initial if counts[r.owner] == 1}
    followups: dict[str, list[_Observation]] = {}
    for row in rows:
        if row.result and row.trigger_kind == "failure":
            followups.setdefault(row.owner, []).append(row)
    if not receipts:
        return [], 0
    traces: dict[str, _Trace] = {}

    def events() -> Iterator[MonitorEvent | None]:
        for event in iter_history(directory):
            if event and event.request_id == "-":
                continue
            if event:
                if event.request_id not in traces:
                    traces[event.request_id] = _Trace()
                traces[event.request_id].observe(event)
            yield event

    scores, invalid, fragments = measure(events())
    tasks = []
    for score in scores:
        try:
            task = _task(score, traces[score.request_id], receipts, now, followups)
        except (ValueError, RecursionError):
            invalid += 1
            continue
        if task:
            tasks.append(task)
    return tasks, invalid + fragments


def _metric(values: list[float]) -> Metric:
    return Metric(value=fmean(values) if values else None, n=len(values))


def _tasks(rows: list[_Task]) -> Tasks:
    return Tasks(
        tasks=len(rows),
        first_pass=_metric([r.first_pass for r in rows if r.first_pass is not None]),
        recurrence=_metric([r.recurrence for r in rows if r.recurrence is not None]),
        repairs=_metric([r.repairs for r in rows]),
        elapsed_ms=_metric([r.elapsed_ms for r in rows if r.elapsed_ms is not None]),
        tokens=_metric([r.tokens for r in rows if r.tokens is not None]),
    )


def _window(
    days: int, now: float, rows: list[_Observation], tasks: list[_Task], gemma: GemmaEffects
) -> Window:
    since = now - days * 86400
    queries = [r for r in rows if r.created >= since]
    workbench = [r for r in queries if r.result]
    active = [t for t in tasks if t.started >= since]
    return Window(
        days=days,
        gemma=gemma,
        desktop=_queries([r for r in queries if not r.result]),
        workbench=_queries(workbench),
        total=_queries(queries),
        all=_tasks(active),
        provided=_tasks([t for t in active if t.provided]),
        not_provided=_tasks([t for t in active if not t.provided]),
        unlinked=len(workbench) - sum(t.linked for t in active),
    )


def read_effects(directory: Path) -> Effects:
    now = datetime.now(UTC)
    stamp = now.timestamp()
    days = get_development_settings().capture.retention_days
    periods = sorted({days, min(7, days)}, reverse=True)
    invalid = 0
    rows = []
    for row in usage.observations(stamp - days * 86400):
        try:
            data = dict(row)
            data["versions"] = parse_unique_json(data["versions"])
            record = _Observation.model_validate(data)
            if record.created > stamp:
                raise ValueError("回执时间异常")
            rows.append(record)
        except (ValueError, TypeError, RecursionError):
            invalid += 1
    unavailable = False
    try:
        tasks, skipped = _history(directory, rows, stamp)
        invalid += skipped
    except (OSError, sqlite3.Error, RuntimeError):
        tasks = []
        unavailable = True
    gemma = read_gemma_effects(periods, stamp)
    return Effects(
        generated_at=now,
        windows=[_window(d, stamp, rows, tasks, gemma[d]) for d in periods],
        invalid=invalid,
        history_unavailable=unavailable,
    )
