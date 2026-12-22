"""按原计划推进开发、独立测试、只读审查和有界修复。"""

import logging
from collections.abc import Callable
from typing import Literal

from workbench.logger import is_request_tracked, log_event
from workbench.logger.workflow_progress import Note
from workbench.tools.execution_evidence import supports_preflight

from .development_flow import DevelopmentFlow
from .role_dispatch import RoleDispatch
from .task_state import RepairBatch, Report, Step, TaskState
from .work_plan import (
    MAX_REPAIR_ROUNDS,
    IndependentTestReport,
    ReviewReport,
    TaskBreakdown,
)

type Stop = tuple[Literal["error", "unavailable", "clarify"], str]


def _changes(
    state: TaskState, plan: TaskBreakdown, step: Step, report: Report
) -> dict[str, object]:
    """缺陷、旧测试归档、修复进度和计数每步只做一次条件写入。"""
    if isinstance(report, ReviewReport) and report.status == "defects":
        count = len(plan.developer_ids)
        tests = tuple(r for r in state.reports[count:] if isinstance(r, IndependentTestReport))
        batch = RepairBatch(passed_tests=tests, finding=report, fixes=())
        changes: dict[str, object] = {
            "reports": state.reports[:count],
            "batches": (*state.batches, batch),
            "status": "ready",
        }
        if state.repair_rounds >= MAX_REPAIR_ROUNDS:
            targets = "、".join(f"T{i}" for i in report.repair_ids(plan))
            source = "独立测试" if step == "test" else "只读审查"
            changes.update(
                status="waiting_confirmation",
                stop_reason="repair_limit",
                question=f"三轮修复后{source}仍发现 {targets} 的代码缺陷，需要人工介入。"
                "请核查原任务回执和工作区，自动修复已停止。",
            )
        return changes
    changes = {"status": "ready" if report.status == "completed" else report.status}
    if report.status != "completed":
        changes["stop_reason"] = "agent_error"
    if step == "review":
        changes["review"] = report
    elif step == "repair":
        current = state.batches[-1]
        batch = current.model_copy(update={"fixes": (*current.fixes, report)})
        changes["batches"] = (*state.batches[:-1], batch)
        if not batch.pending_ids(plan):
            changes["repair_rounds"] = state.repair_rounds + 1
    else:
        changes["reports"] = (*state.reports, report)
    return changes


def run_plan(
    dispatch: RoleDispatch,
    flow: DevelopmentFlow,
    collect: Callable[[int | None, Report], None],
) -> Stop | None:
    state = dispatch.state
    plan = state.breakdown
    assert plan is not None
    for number, prior in state.saved_reports():
        collect(number, prior)
    # 只核对尚未执行的首次开发项，不改变已保存的开发和返修依据。
    unsupported = tuple(
        number
        for number in plan.developer_ids[len(state.reports) :]
        if state.requires_preflight(number)
        and not (dispatch.managed_preflight and supports_preflight(plan.tasks[number - 1].role))
    )
    if unsupported:
        dispatch.save(status="blocked", stop_reason="preflight_unsupported")
        flow.block_preflight()
        targets = "、".join(f"T{i}" for i in unsupported)
        return "unavailable", f"{Note.PREFLIGHT_UNSUPPORTED} 涉及开发项 {targets}。"
    while state.phase != "delivery":
        role, step = state.next_assignment()
        number = state.task_id
        if number is None:
            if missing := state.missing_preflight_ids():
                dispatch.save(status="blocked", stop_reason="preflight_unverified")
                flow.block_review()
                targets = "、".join(f"T{i}" for i in missing)
                return "unavailable", f"{Note.PREFLIGHT_UNVERIFIED} 缺少证据的开发项为 {targets}。"
            flow.start_review()
        else:
            flow.start_task(number)
        report = dispatch.invoke_report(role, step)
        if report is None:
            dispatch.save(status="unconfirmed", stop_reason="invalid_receipt")
            flow.stop("failed", Note.INVALID)
            return (
                "error",
                "缺陷归属、执行回执、自检或复用依据无效，或缺少工具验证证据。请核查已有改动，勿自动重试。",
            )
        collect(number, report)
        if not is_request_tracked(dispatch.request_id):
            log_event("request.tracking.failed", "执行期间监测中断", level=logging.ERROR)
            dispatch.save(
                status="unconfirmed", stop_reason="monitor_interrupted", interrupted_report=report
            )
            return "error", "监测中断，执行结果未确认，勿自动重试。"
        changes = _changes(state, plan, step, report)
        dispatch.save(**changes)
        state = dispatch.state
        if "repair_rounds" in changes:
            log_event("agent.repair.completed", "本轮修复回执已收齐，待重新验证", role=role)
        if (
            isinstance(report, ReviewReport)
            and report.status == "defects"
            and len(state.batches) > 1
        ):
            previous = {
                (item.task_id, item.problem)
                for batch in state.batches[:-1]
                for item in batch.finding.defects
            }
            if any((item.task_id, item.problem) in previous for item in report.defects):
                log_event("agent.defects.repeated", "同一开发项再次报告相同问题描述", role=role)
        if state.needs_intervention:
            log_event(
                "agent.repair.limit", "三轮修复后仍有缺陷，等待人工介入", level=logging.WARNING
            )
            flow.stop("blocked", Note.REPAIR_LIMIT)
            return "clarify", state.question or Note.REPAIR_LIMIT
        if report.status == "defects":
            flow.restore(state, needs_review=True)
        elif report.status in ("blocked", "failed"):
            flow.stop(report.status, Note.BLOCKED if report.status == "blocked" else Note.FAILED)
            return ("unavailable" if report.status == "blocked" else "error"), ""
        elif number is None:
            flow.complete_review()
        else:
            flow.complete_task(number)
    return None
