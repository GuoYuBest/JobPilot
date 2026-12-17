"""本机同源任务决策接口。事件导出与当前决策所需的内容完全分开。"""

import hmac
import logging
import re
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, Response
from pydantic import BaseModel

from core.development import (
    DevelopmentTask,
    TaskDecision,
    decide_development_task,
    get_development_task,
    list_development_task_ids,
)
from core.development.task_decisions import DecisionDeniedError, get_decision_actions
from core.development.task_store import (
    TASK_ID_PATTERN,
    DecisionAction,
    DecisionRecord,
    TaskConflictError,
)
from core.intent import WorkTask
from core.intent.task_state import StopReason, TaskPhase, TaskStatus
from core.logger import log_event, request_context

TASK_PATH = re.compile(rf"/api/tasks(?:/{TASK_ID_PATTERN}(?:/decisions)?)?")


class PlannedTask(WorkTask):
    """原计划的编号从 1 开始，依赖引用这个编号。"""

    id: int


class TaskView(BaseModel):
    """仅公开核对进度与本次操作所需的字段。不返回对话、回执或完整快照。"""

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
    actions: tuple[DecisionAction, ...]
    requires_execution_authorization: bool
    decision_token: str | None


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
    except (ValueError, OSError, sqlite3.Error):
        with request_context(request_id) if request_id else nullcontext():
            log_event("request.failed", "任务数据核对失败", level=logging.ERROR, exc_info=True)
        raise HTTPException(503, "任务数据无法核实，请先核查当前状态，勿自动重试") from None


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

    @router.get("/{request_id}")
    def read_task(request: Request, request_id: str) -> TaskView:
        with _handle_errors(request_id):
            task = _load_task(request_id)
            state = task.state
            actions = get_decision_actions(task)
            document = state.document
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
                tasks=tuple(
                    PlannedTask(id=number, **item.model_dump(by_alias=True))
                    for number, item in enumerate(state.breakdown.tasks, 1)
                )
                if state.breakdown
                else (),
                actions=actions,
                requires_execution_authorization="confirm" in actions and bool(state.breakdown),
                decision_token=sign(request, task) if actions else None,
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
