"""按请求与角色调用归集日常 Gemma 和开发知识的脱敏指标。"""

import logging
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Literal, get_args

from pydantic import AwareDatetime

from backend.config import get_development_settings
from workbench.agents import Role
from workbench.agents.role_agents import RolePhase
from workbench.capture.candidates import _reviews
from workbench.capture.decisions import Skip, Stage
from workbench.capture.sample_store import ReviewSource, observation_sources
from workbench.capture.session import alias
from workbench.evaluation.evaluation import Measurements
from workbench.knowledge import usage
from workbench.logger.retrieval_metrics import SKIP_EVENTS
from workbench.workflow.intent.dispatch import DispatchRun
from workbench.workflow.intent.work_plan import DEVELOPERS
from workbench.workflow.task_store import DevelopmentTask

from .gemma_effects import _observe
from .json_body import parse_unique_json
from .monitor_events import Counter, MonitorEvent
from .rag_effects import _Observation

_MATERIAL = frozenset(("material.read", "material.diff", "material.test", "material.handoff"))
_RETRIEVAL = frozenset(("retrieval.keywords", "retrieval.locate", "retrieval.filter"))
_REREADS = frozenset(("retrieval.reread", "material.reread", "material.diff_reread"))
_DELIVERIES = _MATERIAL | {"retrieval.delivered"}
_AUX_EVENTS = _DELIVERIES | _RETRIEVAL | _REREADS | SKIP_EVENTS.keys()
_CAPTURE_STAGES = get_args(Stage.__value__)
_CAPTURE_REASONS = get_args(Skip.__value__)
_logger = logging.getLogger("uvicorn.monitor")
type GemmaStatus = Literal[
    "completed", "failed", "delivered", "reread", "prepared", "skipped", "lookup"
]


class GemmaRow(Measurements):
    timestamp: AwareDatetime
    stage: str
    role: Role | None
    status: GemmaStatus
    tokens: Counter | None = None
    elapsed_ms: float | None = None
    before_tokens: Counter | None = None
    after_tokens: Counter | None = None
    lookup: Literal["skipped", "error", "miss", "matched", "provided"] | None = None


class RagEntry(Measurements):
    id: str
    version: str


class RagRow(Measurements):
    timestamp: AwareDatetime
    phase: RolePhase
    role: Role
    trigger: Literal["start", "failure"] | None
    result: Literal["completed", "failed"] | None
    latency_ms: float | None
    provided: bool
    entries: list[RagEntry]
    adopted: bool | None = None


class DailyAssistance(Measurements):
    gemma: list[GemmaRow]
    rag: list[RagRow]
    gemma_incomplete: bool
    rag_incomplete: bool


def _gemma_row(event: MonitorEvent) -> GemmaRow | None:
    name = event.event
    status: GemmaStatus
    if name in _MATERIAL | _RETRIEVAL and event.status in ("completed", "failed"):
        status = "failed" if event.status == "failed" else "completed"
    elif name in SKIP_EVENTS:
        status = "skipped"
    elif name in _REREADS and event.after_tokens is not None:
        status = "reread"
    elif (
        name in _DELIVERIES
        and event.status is None
        and event.before_tokens is not None
        and event.after_tokens is not None
    ):
        status = "prepared" if name == "material.handoff" else "delivered"
    else:
        return None
    measured = status in ("completed", "failed")
    material = status in ("delivered", "reread", "prepared")
    return GemmaRow(
        timestamp=event.timestamp,
        stage=name,
        role=event.role,
        status=status,
        tokens=event.gemma_tokens if measured else None,
        elapsed_ms=event.elapsed_ms if measured else None,
        before_tokens=event.before_tokens if material and status != "reread" else None,
        after_tokens=event.after_tokens if material else None,
    )


def _capture_skips(
    snapshot: ReviewSource, request_id: str, runs: dict[str, DispatchRun]
) -> list[GemmaRow]:
    rows: list[GemmaRow] = []
    for source in snapshot.runs:
        metadata = parse_unique_json(source.metadata)
        if (
            not isinstance(metadata, dict)
            or metadata.get("request_id") != request_id
            or metadata.get("version") != 2
            or metadata.get("source") not in ("chat", "manual", "resume")
        ):
            raise ValueError("非本次日常采集")
        for raw in source.records:
            record = parse_unique_json(raw)
            if not isinstance(record, dict) or record.get("event") != "skip":
                continue
            stage, reason = record.get("stage"), record.get("reason")
            if stage not in _CAPTURE_STAGES or reason not in _CAPTURE_REASONS:
                raise ValueError("未知的采集跳过类别")
            call_id = record.get("agent_call_id")
            role = Role(record["role"]) if call_id else None
            if call_id and (call_id not in runs or runs[call_id].role != role):
                raise ValueError("无法核实采集跳过对应的调用")
            rows.append(
                GemmaRow(
                    timestamp=datetime.fromtimestamp(snapshot.started_at, UTC),
                    stage=f"capture.{stage}.{reason}",
                    role=role,
                    status="skipped",
                )
            )
    return rows


def _gemma_lookups(
    task: DevelopmentTask, runs: dict[str, DispatchRun], days: int, now: datetime
) -> tuple[list[GemmaRow], bool]:
    rows: list[GemmaRow] = []
    try:
        snapshots = observation_sources(days, request_alias=alias(task.request_id))
        for snapshot in snapshots:
            if snapshot is None or not 0 < snapshot.started_at <= now.timestamp():
                return [], True
            for review in _reviews(snapshot):
                item = review.item
                if item.request_id != task.request_id or item.metadata["source"] not in (
                    "chat",
                    "manual",
                    "resume",
                ):
                    return [], True
                _observe(review, {})
                if "lookup" not in item.result:
                    continue
                call_id = item.candidate.get("agent_call_id")
                role = Role(item.candidate["role"]) if call_id else None
                if call_id and (call_id not in runs or runs[call_id].role != role):
                    return [], True
                # 采集不记录每次决策的时间戳。该行只展示批次时间与检索结果，
                # 用量仍来自运行日志，避免合并无共同决策编号的两份计量。
                rows.append(
                    GemmaRow(
                        timestamp=datetime.fromtimestamp(snapshot.started_at, UTC),
                        stage=item.candidate["stage"],
                        role=role,
                        status="lookup",
                        lookup=item.result["lookup"],
                    )
                )
            rows.extend(_capture_skips(snapshot, task.request_id, runs))
    except (
        OSError,
        RuntimeError,
        sqlite3.Error,
        ValueError,
        TypeError,
        LookupError,
        OverflowError,
    ) as error:
        _logger.warning("日常任务 Gemma 采集不可用 | type=%s", type(error).__name__)
        return [], True
    return rows, not bool(rows)


def _read_rag(
    task: DevelopmentTask,
    runs: dict[str, DispatchRun],
    since: float,
    until: float,
) -> tuple[list[RagRow], bool]:
    owners = {
        alias(task.request_id + "/" + call_id): run
        for call_id, run in runs.items()
        if run.role in DEVELOPERS
    }
    if not owners:
        incomplete = any(run.role in DEVELOPERS for run in task.state.dispatch_runs)
        return [], incomplete
    result: list[RagRow] = []
    seen: set[str] = set()
    incomplete = False
    try:
        for row in usage.observations(since, owners=tuple(owners)):
            try:
                data = dict(row)
                data["versions"] = parse_unique_json(data["versions"])
                record = _Observation.model_validate(data)
                owner = owners[record.owner]
                if (
                    not since <= record.created <= until
                    or record.result is None
                    or record.trigger_kind == "manual"
                ):
                    raise ValueError("开发检索回执来源不符")
                result.append(
                    RagRow(
                        timestamp=datetime.fromtimestamp(record.created, UTC),
                        phase=owner.phase,
                        role=owner.role,
                        trigger=record.trigger_kind,
                        result=record.result,
                        latency_ms=record.latency_ms,
                        provided=bool(record.provided),
                        entries=[
                            RagEntry(id=key, version=version)
                            for key, version in record.versions.items()
                        ],
                    )
                )
                if record.trigger_kind != "failure":
                    seen.add(record.owner)
            except (ValueError, TypeError, LookupError, RecursionError, OverflowError):
                incomplete = True
    except (OSError, sqlite3.Error) as error:
        _logger.warning("日常开发检索回执不可用 | type=%s", type(error).__name__)
        incomplete = True
    return sorted(result, key=lambda row: row.timestamp), incomplete or seen != owners.keys()


def read_assistance(task: DevelopmentTask, events: Sequence[MonitorEvent]) -> DailyAssistance:
    """复用获准的持久化记录，缺失用量或反馈留空，读取本身不会调用模型。"""
    if task.is_evaluation:
        raise ValueError("评测任务不属于日常开发")
    now = datetime.now(UTC)
    days = get_development_settings().capture.retention_days
    runs = {run.agent_call_id: run for run in task.state.dispatch_runs if run.agent_call_id}
    gemma: list[GemmaRow] = []
    invalid = False
    since = now.timestamp() - days * 86400
    starts: list[float] = []
    finishes: list[float] = []
    for event in events:
        if event.request_id != task.request_id:
            continue
        if event.event == "request.started":
            starts.append(event.timestamp.timestamp())
        if event.event == "request.finished":
            finishes.append(event.timestamp.timestamp())
        if row := _gemma_row(event):
            if event.agent_call_id is not None and (
                event.agent_call_id not in runs or runs[event.agent_call_id].role != event.role
            ):
                invalid = True
                continue
            gemma.append(row)
            if row.status in ("completed", "failed") and (
                row.tokens is None or row.elapsed_ms is None
            ):
                invalid = True
        elif event.event in _AUX_EVENTS:
            invalid = True
    lookups, capture_incomplete = _gemma_lookups(task, runs, days, now)
    rag, rag_incomplete = _read_rag(
        task,
        runs,
        max(since, min(starts, default=since)),
        min(now.timestamp(), max(finishes, default=now.timestamp())),
    )
    return DailyAssistance(
        gemma=gemma + lookups,
        rag=rag,
        gemma_incomplete=invalid or capture_incomplete,
        rag_incomplete=rag_incomplete,
    )
