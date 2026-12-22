"""本机同源任务决策接口。事件导出与当前决策所需的内容完全分开。"""

import hmac
import logging
import re
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, Response
from pydantic import BaseModel, Field

from workbench.logger import AgentCallId, log_event, request_context
from workbench.workflow.entry import (
    DevelopmentTask,
    TaskDecision,
    decide_development_task,
    get_development_task,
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
    MissingDispatchHistoryError,
    TaskConflictError,
    read_task_summaries,
)

TASK_PATH = re.compile(rf"/api/tasks(?:/summaries|/{TASK_ID_PATTERN}(?:/decisions)?)?")
_logger = logging.getLogger("uvicorn.monitor")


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
    repair_source_request_id: str | None = Field(
        default=None, pattern=rf"^{TASK_ID_PATTERN}$", exclude_if=lambda value: value is None
    )


def public_dispatch_run(run: DispatchRun) -> DispatchRun:
    """只交付已有的运行统计。执行凭据由宿主用于验收核对。"""
    return run.model_copy(update={"standard_tools": None, "proof": None})


class DecisionReceipt(BaseModel):
    request_id: str
    revision: int
    action: DecisionAction
    status: TaskStatus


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
    task = get_development_task(request_id)
    if task is None:
        raise HTTPException(404, "任务不存在")
    return task


def create_task_router() -> APIRouter:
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
    def list_summaries() -> dict[str, str]:
        with _handle_errors():
            summaries = read_request_summaries()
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
