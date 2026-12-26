"""本机同源任务决策接口。事件导出与当前决策所需的内容完全分开。"""

import hmac
import logging
import re
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, Response
from pydantic import BaseModel, Field

from workbench.agents import Role
from workbench.logger import AgentCallId, log_event, request_context
from workbench.workflow.entry import (
    DevelopmentTask,
    TaskDecision,
    decide_development_task,
    list_development_task_ids,
)
from workbench.workflow.intent import WorkTask
from workbench.workflow.intent.dispatch import DispatchPlan, DispatchRun
from workbench.workflow.intent.task_state import StopReason, TaskPhase, TaskState, TaskStatus
from workbench.workflow.intent.work_plan import MAX_REPAIR_ROUNDS, IndependentTestReport
from workbench.workflow.request_summaries import read_request_summaries
from workbench.workflow.task_decisions import DecisionDeniedError, get_decision_actions
from workbench.workflow.task_store import (
    TASK_ID_PATTERN,
    DecisionAction,
    DecisionRecord,
    ExecutionHandoff,
    MissingDispatchHistoryError,
    TaskConflictError,
    read_classified_task_snapshots,
    read_task_snapshot,
    read_task_summaries,
)

from .event_feed import EventFeed
from .monitor_events import MonitorEvent

TASK_PATH = re.compile(rf"/api/tasks(?:/summaries|/{TASK_ID_PATTERN}(?:/decisions)?)?")
_HISTORY_TYPE = "application/vnd.jobpilot.task-history+json"
_logger = logging.getLogger("uvicorn.monitor")
_REQUEST_BOUNDARIES = frozenset(
    {
        "request.started",
        "request.resumed",
        "request.confirmed",
        "request.finished",
        "request.failed",
        "request.cancelled",
        "request.tracking.failed",
        "request.blocked",
        "request.paused",
    }
)
_CALL_END = frozenset(
    {
        "chain.completed",
        "chain.failed",
        "execution.report",
        "execution.invalid",
        "agent.empty",
        "agent.defects",
    }
)


class PlannedTask(WorkTask):
    """原计划的编号从 1 开始，依赖引用这个编号。"""

    id: int


class TaskReceipt(BaseModel):
    """保留角色答复原文，按真实调度顺序关联计划编号。"""

    task_id: int
    agent_call_id: AgentCallId | None = Field(default=None, exclude_if=lambda value: value is None)
    kind: Literal["development", "test", "repair", "review"]
    round: int
    message: str


class DefectBatch(BaseModel):
    test_id: int | None
    target_ids: tuple[int, ...]
    pending_ids: tuple[int, ...]


def _iter_defect_batches(state: TaskState) -> Iterator[DefectBatch]:
    """只展示已归档退回的任务编号，不下发问题原文、定位和复现证据。"""
    plan = state.breakdown
    if not plan:
        return
    for batch in state.batches:
        yield DefectBatch(
            test_id=plan.test_ids[len(batch.passed_tests)]
            if isinstance(batch.finding, IndependentTestReport)
            else None,
            target_ids=batch.finding.repair_ids(plan),
            pending_ids=batch.pending_ids(plan),
        )


def _iter_receipts(state: TaskState) -> Iterator[TaskReceipt]:
    plan = state.breakdown
    if not plan:
        return
    runs = iter(state.receipt_runs())
    cycle = 0
    for number, report in state.saved_reports():
        run = next(runs, None)
        call_id = run.agent_call_id if run else None
        if number is not None:
            yield TaskReceipt(
                agent_call_id=call_id,
                task_id=number,
                kind="test" if number in plan.test_ids else "repair" if cycle else "development",
                round=cycle,
                message=report.message,
            )
        elif report.status == "defects":
            # 总审查无单独任务编号，仅把明确引用开发项的缺陷回执归到对应项。
            for target in report.repair_ids(plan):
                yield TaskReceipt(
                    task_id=target,
                    kind="review",
                    round=cycle,
                    message=report.message,
                    agent_call_id=call_id,
                )
        if report.status == "defects":
            cycle += 1


class PreflightCheck(BaseModel):
    task_id: int
    verified: bool


class TaskView(BaseModel):
    """本机页面可核对任务摘要与子任务回执，不返回对话历史或完整快照。"""

    request_id: str
    revision: int
    status: TaskStatus
    phase: TaskPhase
    task_id: int | None
    completed_ids: tuple[int, ...]
    delivery_commit: str | None
    repair_rounds: int
    stop_reason: StopReason | None
    timeline: tuple[DecisionRecord, ...]
    question: str | None
    pending_clarification: str | None
    goal: str | None
    scope: str | None
    acceptance: str | None
    tasks: tuple[PlannedTask, ...]
    dispatch: DispatchPlan | None
    dispatch_runs: tuple[DispatchRun, ...]
    preflight_checks: tuple[PreflightCheck, ...]
    summary: str | None
    receipts: tuple[TaskReceipt, ...]
    defect_batches: tuple[DefectBatch, ...] = Field(max_length=MAX_REPAIR_ROUNDS + 1)
    actions: tuple[DecisionAction, ...]
    requires_execution_authorization: bool
    decision_token: str | None
    recent_call: AgentCallId | None = None
    execution_handoff: ExecutionHandoff | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    repair_source_request_id: str | None = Field(
        default=None, pattern=rf"^{TASK_ID_PATTERN}$", exclude_if=lambda value: value is None
    )


def public_dispatch_run(run: DispatchRun) -> DispatchRun:
    """只交付已有的运行统计。执行凭据由宿主用于验收核对。"""
    return run.model_copy(update={"standard_tools": None, "proof": None, "role_thread": None})


def recent_task_call(
    task: DevelopmentTask, events: tuple[MonitorEvent, ...], now: datetime
) -> AgentCallId | None:
    """完整的新调用片段说明近期活动，无法证明原进程仍存活。"""
    state = task.state
    if state.status != "unconfirmed" or state.stop_reason is not None:
        return None
    handoff = task.execution_handoff
    if handoff and (handoff.deferred or handoff.claimed_at is None):
        return None
    rows = [row for row in events if row.request_id == task.request_id]
    boundary = next(
        (i for i in range(len(rows) - 1, -1, -1) if rows[i].event in _REQUEST_BOUNDARIES),
        None,
    )
    if boundary is None or rows[boundary].event not in ("request.started", "request.resumed"):
        return None
    if task.timeline and (
        rows[boundary].event != "request.resumed"
        or rows[boundary].timestamp < task.timeline[-1].timestamp
        or (handoff and handoff.claimed_at and rows[boundary].timestamp < handoff.claimed_at)
    ):
        return None
    invocation = rows[boundary + 1 :]
    start = next((row for row in reversed(invocation) if row.event == "agent.started"), None)
    if start is None or not start.agent_call_id:
        return None
    expected_role = None
    if state.phase in ("document", "breakdown"):
        expected_role = Role.PROJECT_MANAGER
    elif state.phase == "review":
        expected_role = Role.CODE_REVIEWER
    elif state.phase == "task" and state.breakdown and state.task_id is not None:
        expected_role = state.breakdown.tasks[state.task_id - 1].role
    if start.role is not expected_role or start.agent_call_id in {
        run.agent_call_id for run in state.dispatch_runs
    }:
        return None
    call = [row for row in invocation if row.agent_call_id == start.agent_call_id]
    last_activity = next(
        (row.timestamp for row in reversed(call) if row.event != "execution.silent"),
        start.timestamp,
    )
    if (
        sum(row.event == "agent.started" for row in call) != 1
        or any(row.role != expected_role or row.event in _CALL_END for row in call)
        or start.timestamp < rows[boundary].timestamp
        or not timedelta(0) <= now - last_activity < timedelta(minutes=5)
    ):
        return None
    return start.agent_call_id


def _read_recent_call(task: DevelopmentTask, feed: EventFeed | None) -> AgentCallId | None:
    if feed is None or task.state.status != "unconfirmed" or task.state.stop_reason is not None:
        return None
    update = feed.read()
    if update is None or update[2].skipped:
        return None
    return recent_task_call(task, update[2].events, datetime.now(UTC))


class DecisionReceipt(BaseModel):
    request_id: str
    revision: int
    action: DecisionAction
    status: TaskStatus


class TaskHistoryStatus(BaseModel):
    revision: int
    status: TaskStatus
    delivered: bool


class TaskHistory(BaseModel):
    summaries: dict[str, str]
    states: dict[str, TaskHistoryStatus]


@contextmanager
def _handle_errors(request_id: str | None = None) -> Iterator[None]:
    try:
        yield
    except DecisionDeniedError:
        raise HTTPException(403, "当前权限或任务范围不允许该操作") from None
    except TaskConflictError:
        raise HTTPException(409, "请核对任务版本、当前问题和可用操作，勿自动重试") from None
    except (ValueError, OSError, sqlite3.Error) as error:
        if request_id:
            with request_context(request_id):
                log_event("request.failed", "任务数据核对失败", level=logging.ERROR, exc_info=True)
        else:
            # 监测台读取失败不代表原任务执行失败，不能向其事件流写入新状态。
            _logger.warning("任务读取失败 | error=%s", type(error).__name__)
            if isinstance(error, MissingDispatchHistoryError):
                raise HTTPException(
                    503,
                    "任务快照格式不兼容，缺少调用记录，无法核实进度",
                    headers={"X-JobPilot-Snapshot": "missing-dispatch-history"},
                ) from None
        raise HTTPException(503, "任务数据无法核实，请检查存储和快照格式，勿自动重试") from None


def _load_task(request_id: str) -> DevelopmentTask:
    task = read_task_snapshot(request_id)
    if task is None:
        raise HTTPException(404, "任务不存在")
    return task


def create_task_router(feed: EventFeed | None = None) -> APIRouter:
    """服务重启使旧页面的令牌失效，任务及已提交的决定仍从原库读取。"""
    router = APIRouter(prefix="/api/tasks")
    secret = secrets.token_bytes(32)

    def sign(request: Request, task: DevelopmentTask) -> str:
        origin = f"{request.url.scheme}://{request.headers['host'].lower()}"
        snapshot = task.model_dump_json(by_alias=True)
        return hmac.digest(secret, f"{origin}\n{snapshot}".encode(), "sha256").hex()

    @router.get("")
    def list_tasks() -> tuple[str, ...]:
        with _handle_errors():
            ids = list_development_task_ids()
            if any(not re.fullmatch(TASK_ID_PATTERN, item) for item in ids):
                raise ValueError("任务索引无效")
            return ids

    @router.get("/summaries")
    def list_summaries(request: Request, response: Response) -> dict[str, str] | TaskHistory:
        with _handle_errors():
            summaries = read_request_summaries()
            response.headers["Vary"] = "Accept"
            if request.headers.get("accept") == _HISTORY_TYPE:
                states: dict[str, TaskHistoryStatus] = {}
                for task in read_classified_task_snapshots(limit=4000):
                    if not isinstance(task, DevelopmentTask):
                        continue
                    if summary := task.summary:
                        summaries[task.request_id] = summary
                    states[task.request_id] = TaskHistoryStatus(
                        revision=task.revision,
                        status=task.state.status,
                        delivered=task.delivery is not None,
                    )
                return TaskHistory(summaries=summaries, states=states)
            saved, skipped = read_task_summaries()
            if skipped:
                _logger.warning("跳过无法核实的任务摘要 | count=%d", skipped)
            return summaries | saved

    @router.get("/{request_id}")
    def read_task(request: Request, request_id: str) -> TaskView:
        with _handle_errors():
            task = _load_task(request_id)
            state = task.state
            actions = get_decision_actions(task)
            document = state.document
            plan = state.breakdown
            missing_preflight = set(state.missing_preflight_ids(include_interrupted_prefix=True))
            return TaskView(
                request_id=task.request_id,
                revision=task.revision,
                status=state.status,
                phase=state.phase,
                task_id=state.task_id,
                completed_ids=state.completed_ids,
                delivery_commit=task.delivery.commit_id if task.delivery else None,
                repair_rounds=state.repair_rounds,
                stop_reason=state.stop_reason
                or (
                    "unknown_result"
                    if state.status in ("unconfirmed", "cancel_requested")
                    else None
                ),
                timeline=task.timeline,
                question=state.question,
                pending_clarification=task.pending_clarification
                if "supplement" in actions
                else None,
                goal=document.goal if document else None,
                scope=document.scope if document else None,
                acceptance=document.acceptance if document else None,
                summary=task.summary,
                receipts=tuple(_iter_receipts(state)),
                defect_batches=tuple(_iter_defect_batches(state)),
                dispatch=state.breakdown.dispatch if state.breakdown else None,
                dispatch_runs=tuple(map(public_dispatch_run, state.dispatch_runs)),
                preflight_checks=tuple(
                    PreflightCheck(task_id=number, verified=number not in missing_preflight)
                    for number in (plan.developer_ids if plan else ())
                    if state.requires_preflight(number)
                ),
                tasks=tuple(
                    PlannedTask(id=number, **item.model_dump(by_alias=True, exclude={"case_ids"}))
                    for number, item in enumerate(state.breakdown.tasks, 1)
                )
                if state.breakdown
                else (),
                actions=actions,
                requires_execution_authorization="confirm" in actions and bool(state.breakdown),
                decision_token=sign(request, task) if actions else None,
                recent_call=_read_recent_call(task, feed),
                execution_handoff=task.execution_handoff
                if state.status in ("ready", "unconfirmed", "cancel_requested")
                else None,
                repair_source_request_id=task.repair_origin.request_id
                if task.repair_origin
                else None,
            )

    @router.post("/{request_id}/decisions")
    def decide_task(
        request: Request,
        response: Response,
        background: BackgroundTasks,
        request_id: str,
        decision: TaskDecision,
    ) -> DecisionReceipt:
        with _handle_errors(request_id):
            task = _load_task(request_id)
            if decision.expected_revision != task.revision:
                raise TaskConflictError("版本已变化")
            tokens = request.headers.getlist("x-jobpilot-decision")
            if len(tokens) != 1 or not hmac.compare_digest(
                tokens[0].encode(), sign(request, task).encode()
            ):
                raise HTTPException(403, "请重新读取当前任务并核对版本")
            accepted, continuation = decide_development_task(task, decision)
            if continuation is not None:
                response.status_code = 202
                background.add_task(continuation)
            return DecisionReceipt(
                request_id=accepted.request_id,
                revision=accepted.revision,
                action=decision.action,
                status=accepted.state.status,
            )

    return router
