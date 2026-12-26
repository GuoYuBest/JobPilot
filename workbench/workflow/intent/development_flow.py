"""本次调用的脱敏进度，恢复时仅从已验证的任务状态投影。"""

import logging
from typing import cast

from workbench.agents import Role
from workbench.logger import is_request_tracked, log_event
from workbench.logger.workflow_progress import (
    DocumentField,
    Note,
    Stage,
    StageProgress,
    Status,
    TaskProgress,
    WorkflowProgress,
    summarize_field,
)

from .task_state import TaskState
from .work_plan import RequirementDocument, TaskBreakdown


def _task_stage(role: Role) -> Stage:
    return "testing" if role == Role.TEST_ENGINEER else "development"


class DevelopmentFlow:
    """只维护本轮脱敏视图。分派顺序取自 TaskBreakdown，不从监测数据恢复执行。"""

    def __init__(self, request_id: str) -> None:
        self._request_id = request_id
        self._stages: dict[Stage, StageProgress] = {}
        self._topics: dict[DocumentField, str] | None = None
        self._tasks: dict[int, TaskProgress[Role]] = {}
        self._stage: Stage = "enhancement"
        self._active_id: int | None = None
        self._restoring = False

    def restore(self, state: TaskState, *, needs_review: bool, prepare_only: bool = False) -> None:
        """一次发布完整视图，避免将已完成的步骤再次显示为运行中。"""
        if state.document is None or state.document.verdict != "ready":
            return
        self._restoring = True
        self._active_id = None
        try:
            self.start_analysis(prepare_only=prepare_only)
            self.record_document(state.document)
            if state.breakdown is not None:
                self.record_plan(state.breakdown, needs_review=needs_review)
                for number in state.completed_ids:
                    self.start_task(number)
                    self.complete_task(number)
                if state.pending_fixes:
                    self._stage = "development"
                    self._set_stage("development", "pending", Note.REPAIR)
                if state.review is not None:
                    self.complete_review()
        finally:
            self._restoring = False
        self._publish()

    def _set_stage(self, stage: Stage, status: Status, note: Note | None = None) -> None:
        self._stages[stage] = StageProgress(stage=stage, status=status, summary=note)

    def _publish(self) -> None:
        if self._restoring:
            return
        if not is_request_tracked(self._request_id):
            log_event("request.tracking.failed", "流程记录目的地不可用", level=logging.ERROR)
            raise RuntimeError("流程监测中断")
        progress = WorkflowProgress[Role](
            stages=tuple(self._stages.values()),
            document=self._topics,
            tasks=tuple(self._tasks.values()) or None,
        )
        log_event("request.workflow", "开发流程进度更新", progress=progress)
        if not is_request_tracked(self._request_id):
            log_event("request.tracking.failed", "流程监测中断", level=logging.ERROR)
            raise RuntimeError("流程监测中断")

    def start_analysis(self, *, prepare_only: bool = False) -> None:
        self._set_stage("intent", "completed", None if prepare_only else Note.AUTHORIZED)
        self._set_stage("enhancement", "running", Note.ENHANCING)
        self._publish()

    def record_document(self, document: RequirementDocument) -> None:
        self._topics = {
            cast(DocumentField, key): summarize_field(value)
            for key, value in document.model_dump(exclude={"verdict", "locations", "cases"}).items()
            if value
        }
        if document.verdict != "ready":
            note = Note.CLARIFY if document.verdict == "clarify" else Note.CONFLICT
            self._set_stage("enhancement", "blocked", note)
            self._set_stage("validation", "blocked", note)
            self._set_stage("document", "blocked", note)
            self.stop("blocked", note)
            return
        self._set_stage("enhancement", "completed", Note.ENHANCED)
        self._set_stage("validation", "completed", Note.VALIDATED)
        self._set_stage("document", "completed", Note.DOCUMENTED)
        self._stage = "breakdown"
        self._set_stage(self._stage, "running")
        self._publish()

    def record_plan(self, plan: TaskBreakdown, *, needs_review: bool) -> None:
        self._tasks.clear()
        for number in plan.task_order:
            task = plan.tasks[number - 1]
            self._tasks[number] = TaskProgress[Role](
                id=number,
                title=summarize_field(task.title),
                role=task.role,
                priority=task.priority,
                dependsOn=task.depends_on,
                acceptance=summarize_field(task.acceptance),
                status="pending",
            )
        self._set_stage("breakdown", "completed")
        self._set_stage("prioritization", "completed", Note.ORDERED)
        stages = {_task_stage(task.role) for task in plan.tasks}
        if needs_review:
            stages.add("review")
        for stage in ("development", "testing", "review"):
            if stage in stages:
                self._set_stage(stage, "pending")
            else:
                self._set_stage(stage, "skipped", Note.NOT_ASSIGNED)
        self._set_stage("delivery", "pending", Note.AWAITING)
        self._publish()

    def start_task(self, number: int) -> None:
        task = self._tasks[number]
        self._active_id = number
        self._stage = _task_stage(task.role)
        self._tasks[number] = task.model_copy(update={"status": "running"})
        self._set_stage(self._stage, "running")
        self._publish()

    def complete_task(self, number: int) -> None:
        self._tasks[number] = self._tasks[number].model_copy(
            update={"status": "completed", "summary": Note.RECEIVED}
        )
        self._active_id = None
        if all(
            item.status == "completed"
            for item in self._tasks.values()
            if _task_stage(item.role) == self._stage
        ):
            self._set_stage(self._stage, "completed", Note.RECEIVED)
        else:
            self._set_stage(self._stage, "pending")
        self._publish()

    def start_review(self) -> None:
        self._stage = "review"
        self._set_stage("review", "running")
        self._publish()

    def block_preflight(self) -> None:
        self._stage = "development"
        self.stop("blocked", Note.PREFLIGHT_UNSUPPORTED)

    def start_plan_rework(self) -> None:
        self._stage = "breakdown"
        self._set_stage("breakdown", "running")
        self._publish()

    def block_review(self) -> None:
        self._stage = "review"
        self.stop("blocked", Note.PREFLIGHT_UNVERIFIED)

    def complete_review(self) -> None:
        self._set_stage("review", "completed", Note.REVIEWED)
        self._publish()

    def cancel(self, state: TaskState) -> None:
        """取消与回执同时到达时，以落盘结果为准，一次发布剩余步骤的停止状态。"""
        self._restoring = True
        try:
            if self._active_id is not None and self._active_id in state.completed_ids:
                self.complete_task(self._active_id)
            if state.review and state.review.status == "completed":
                self.complete_review()
        finally:
            self._restoring = False
        if self._stages[self._stage].status == "completed":
            self._stage = "delivery"
        self.stop("blocked", Note.CANCELLED)

    def stop(self, status: Status, reason: Note) -> None:
        if not is_request_tracked(self._request_id):
            return
        self._set_stage(self._stage, status, reason)
        for number, task in self._tasks.items():
            if number == self._active_id:
                self._tasks[number] = task.model_copy(update={"status": status, "summary": reason})
            elif task.status == "pending":
                self._tasks[number] = task.model_copy(
                    update={"status": "blocked", "summary": Note.STOPPED}
                )
        for stage, item in self._stages.items():
            if item.status in ("running", "pending") and stage != self._stage:
                self._set_stage(stage, "blocked", Note.STOPPED)
        self._set_stage("delivery", "blocked", reason if reason == Note.CANCELLED else Note.STOPPED)
        self._publish()
