"""本机宿主校验人工操作。编号、版本、角色和范围都以任务库为准。"""

import os
from time import perf_counter
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.config import DevelopmentSettings, get_development_settings
from workbench.agents import ROLE_REGISTRY
from workbench.capture.session import capture_request
from workbench.logger import configure_llm_logging, is_request_tracked, log_event, request_context
from workbench.logger.llm_log import get_llm_log_directory
from workbench.models.codex_workspace import CHILD_MARKER
from workbench.workflow.intent.intent_router import match_roles
from workbench.workflow.intent.task_state import TaskPersistenceError

from .request_logging import log_request_start
from .task_store import (
    DecisionAction,
    DecisionRecord,
    DevelopmentTask,
    TaskConflictError,
    TaskSession,
    get_development_task,
    read_task_snapshot,
    validate_repair_source,
)


class DecisionDeniedError(RuntimeError):
    """当前宿主、角色权限或已确认范围不允许该操作。"""


class TaskDecision(BaseModel):
    """只有确认可以明确授权，只有未拆分的问题可以接收正文。"""

    model_config = ConfigDict(
        strict=True,
        frozen=True,
        extra="forbid",
        hide_input_in_errors=True,
        str_strip_whitespace=True,
    )
    action: DecisionAction
    expected_revision: int = Field(ge=1, le=2**53 - 1)
    authorize_execution: bool | None = None
    clarification: str | None = Field(default=None, min_length=1, max_length=4096)

    @model_validator(mode="after")
    def validate_action(self) -> Self:
        if self.action == "confirm":
            if self.authorize_execution is None:
                raise ValueError("确认须明确是否授权执行")
            if self.authorize_execution and "clarification" in self.model_fields_set:
                raise ValueError("执行授权不能同时修改计划")
        elif "authorize_execution" in self.model_fields_set:
            raise ValueError("补充或取消不能授权")
        elif self.action == "supplement" and not self.clarification:
            raise ValueError("需要补充说明")
        elif self.action == "cancel" and "clarification" in self.model_fields_set:
            raise ValueError("取消不接收正文")
        return self


def is_initial_linked_planning(task: DevelopmentTask) -> bool:
    """关联任务首次只读确认后、首个角色调用前的快照。"""
    return (
        task.repair_origin is not None
        and task.state.status == "ready"
        and task.state.breakdown is None
        and not task.state.dispatch_runs
        and bool(task.timeline)
        and task.timeline[0].action == "confirm"
        and task.timeline[0].expected_revision == 1
        and not task.timeline[0].authorized
        and all(item.action == "confirm" and not item.authorized for item in task.timeline)
    )


def get_decision_actions(task: DevelopmentTask) -> tuple[DecisionAction, ...]:
    """仅描述当前位置，实际操作仍须独立核验宿主配置与版本。"""
    if task.is_evaluation:
        return (
            ("cancel",)
            if task.state.status in ("waiting_confirmation", "ready", "unconfirmed")
            else ()
        )
    if task.state.needs_intervention and task.state.status == "waiting_confirmation":
        return ("cancel",)
    if (
        task.state.status == "ready"
        and task.execution_handoff is not None
        and not task.execution_handoff.deferred
    ):
        return ("cancel",)
    if task.state.breakdown is None:
        if (
            task.state.status == "ready"
            and task.execution_handoff is not None
            and task.execution_handoff.deferred
        ):
            return ("confirm", "cancel")
        if task.repair_origin is not None and (
            task.state.status == "waiting_confirmation"
            or (task.state.status == "ready" and task.timeline)
        ):
            return ("cancel",)
        if task.state.status == "waiting_confirmation":
            return ("confirm", "supplement", "cancel")
    if task.state.status in ("waiting_confirmation", "ready"):
        return ("confirm", "cancel")
    if task.state.status == "unconfirmed":
        return ("cancel",)
    return ()


def check_resume_config(
    task: DevelopmentTask, settings: DevelopmentSettings, *, execute: bool
) -> None:
    """自动分派关闭时，只允许继续由可信手动入口新建的原任务。"""
    if (
        not settings.enabled
        or (not settings.auto_route and task.source != "manual")
        or (execute and not settings.allow_writes)
    ):
        raise DecisionDeniedError("当前配置不允许继续")


def _check_scope(task: DevelopmentTask, *, execute: bool) -> None:
    """只读确认用于完善计划，执行确认须核对已有定稿与角色范围。"""
    state = task.state
    plan = state.breakdown
    if execute != (plan is not None):
        raise DecisionDeniedError("授权须与当前已核实的计划一致")
    if state.decision is not None:
        roles = match_roles(state.decision)
        if not roles or any(not ROLE_REGISTRY[role].can_execute for role in roles):
            raise DecisionDeniedError("任务角色或能力不允许执行")
        if not state.can_resume_plan(roles):
            raise DecisionDeniedError("计划超出原任务角色范围或缺少独立测试依据")
    if execute and (
        not state.decision
        or not state.document
        or state.document.verdict != "ready"
        or not state.document.scope
        or task.pending_clarification is not None
        or (not task.request.text.strip() and not task.clarifications)
    ):
        raise DecisionDeniedError("无法核实当前任务范围")


def validate_linked_repair(task: DevelopmentTask) -> None:
    """确认和实际启动共用同一份关联来源校验。"""
    origin = task.repair_origin
    if origin is None:
        return
    from .repair_entry import validate_repair_case

    source = read_task_snapshot(origin.request_id)
    if source is None:
        raise TaskConflictError("关联修复的原任务不存在")
    validate_repair_source(source, origin)
    validate_repair_case(origin)


def check_execution_handoff(task: DevelopmentTask, settings: DevelopmentSettings) -> bool:
    """重新核对确认后可能变化的条件，返回早已记录的当次授权。"""
    handoff = task.execution_handoff
    if handoff is None or handoff.claimed_at is not None or task.is_evaluation:
        raise TaskConflictError("找不到尚未领取的确认")
    check_resume_config(task, settings, execute=handoff.authorized)
    _check_scope(task, execute=handoff.authorized)
    validate_linked_repair(task)
    return handoff.authorized


def _require_linked_monitoring(session: TaskSession) -> None:
    if not is_request_tracked(session.request_id):
        try:
            session.save(status="unconfirmed", question=None, stop_reason="monitor_interrupted")
        except TaskPersistenceError as error:
            raise OSError("关联修复监测中断，停止状态待核实") from error
        raise OSError("关联修复监测中断，未启动角色")


def _has_recorded_start(task: DevelopmentTask, settings: DevelopmentSettings) -> bool:
    from workbench.monitor.backend.event_feed import iter_history

    directory = get_llm_log_directory(settings.logging)
    return any(
        event is not None
        and event.request_id == task.request_id
        and event.event == "request.started"
        for event in iter_history(directory)
    )


def apply_task_decision(task: DevelopmentTask, decision: TaskDecision) -> TaskSession:
    """可信入口只接收本机读出的快照。条件写入成功前不调度任何角色。"""
    started = perf_counter()
    if CHILD_MARKER in os.environ:
        raise DecisionDeniedError("禁止递归调用")
    if (
        task.revision != decision.expected_revision
        or decision.action not in get_decision_actions(task)
        or get_development_task(task.request_id) != task
    ):
        raise TaskConflictError("任务版本或暂停位置已变化")
    settings = get_development_settings()
    execute = decision.authorize_execution is True
    if decision.action == "confirm":
        check_resume_config(task, settings, execute=execute)
        _check_scope(task, execute=execute)
        validate_linked_repair(task)
    session = TaskSession(task)
    with request_context(task.request_id):
        configure_llm_logging(settings.logging)
        record = DecisionRecord(
            action=decision.action, expected_revision=decision.expected_revision, authorized=execute
        )
        session.apply_decision(record, decision.clarification)
        elapsed_ms = round((perf_counter() - started) * 1000, 2)
        if decision.action == "confirm":
            is_linked_start = is_initial_linked_planning(session.task)
            if is_linked_start and (not task.timeline or not _has_recorded_start(task, settings)):
                log_request_start(task.request.text, execute=False, entry="manual")
                _require_linked_monitoring(session)
            log_event(
                "request.confirmed", "已确认当前任务", authorized=execute, elapsed_ms=elapsed_ms
            )
            if is_linked_start:
                _require_linked_monitoring(session)
        elif decision.action == "supplement":
            log_event("request.supplemented", "已保存补充说明", elapsed_ms=elapsed_ms)
        else:
            log_event("request.cancelled", "已取消后续步骤", elapsed_ms=elapsed_ms)
            with capture_request(
                settings.capture, task.request_id, resume=True, excluded=task.is_evaluation
            ) as capture:
                if capture:
                    capture.begin(resume=True, chat=True, build=None)
                    capture.finalize(
                        session.state.status, session.state, len(session.state.dispatch_runs)
                    )
    return session
