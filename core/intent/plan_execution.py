"""按原计划推进开发、独立测试、只读审查和有界修复。"""

import logging
from collections.abc import Callable, Iterator
from typing import Literal

from core.logger import is_request_tracked, log_event
from core.logger.workflow_progress import Note
from core.roles import Role

from .development_flow import DevelopmentFlow
from .execution_report import ExecutionReport
from .task_state import RepairBatch, TaskRecorder, TaskState
from .work_plan import MAX_REPAIR_ROUNDS, IndependentTestReport, ReviewReport, TaskBreakdown

type Step = Literal["task", "test", "repair", "review"]
type Report = ExecutionReport | ReviewReport
type Stop = tuple[Literal["error", "unavailable", "clarify"], str]


def read_report(
    reply: str, role: Role, step: Step = "task", plan: TaskBreakdown | None = None
) -> Report | None:
    """只有独立测试和只读审查接受结构化缺陷，普通失败一律停止。"""
    report: Report
    try:
        if step in ("test", "review"):
            if plan is None:
                raise ValueError("验证缺少原计划")
            schema = IndependentTestReport if step == "test" else ReviewReport
            report = schema.model_validate_json(reply)
            report.repair_ids(plan)
        else:
            report = ExecutionReport.model_validate_json(reply)
    except ValueError:
        log_event(
            "agent.review.invalid" if step == "review" else "execution.invalid",
            "角色回执或缺陷归属无效",
            role=role,
            level=logging.ERROR,
            exc_info=True,
        )
        return None
    if report.status == "defects":
        log_event("agent.defects", "已确认代码缺陷", role=role, level=logging.WARNING)
    elif step == "review" and report.status != "completed":
        log_event(
            "agent.review.blocked" if report.status == "blocked" else "agent.review.failed",
            "只读审查未完成",
            role=role,
            level=logging.WARNING if report.status == "blocked" else logging.ERROR,
        )
    else:
        log_event(
            "execution.report",
            "角色执行回执",
            role=role,
            status=report.status,
            level={"completed": logging.INFO, "blocked": logging.WARNING, "failed": logging.ERROR}[
                report.status
            ],
        )
    return report


def _saved_reports(state: TaskState, plan: TaskBreakdown) -> Iterator[tuple[int | None, Report]]:
    """重建入口所需的全部证据，不把历史答复重新发送给角色。"""
    count = len(plan.developer_ids)
    yield from zip(plan.developer_ids, state.reports[:count], strict=False)
    for batch in state.batches:
        yield from zip(plan.test_ids, batch.passed_tests, strict=False)
        test_id = (
            plan.test_ids[len(batch.passed_tests)]
            if isinstance(batch.finding, IndependentTestReport)
            else None
        )
        yield test_id, batch.finding
        yield from zip(batch.finding.repair_ids(plan), batch.fixes, strict=False)
    yield from zip(plan.test_ids, state.reports[count:], strict=False)
    if state.review:
        yield None, state.review


def _next_step(state: TaskState, plan: TaskBreakdown) -> tuple[Role, Step, dict[str, object]]:
    assert state.document is not None
    number = state.task_id
    material: dict[str, object] = {"document": state.document.model_dump()}
    is_independent_test = number in plan.test_ids and bool(plan.developer_ids)
    if number is None or is_independent_test:
        material["development"] = [
            {"id": i, "title": plan.tasks[i - 1].title, "role": plan.tasks[i - 1].role}
            for i in plan.developer_ids
        ]
    if number is None:
        return Role.CODE_REVIEWER, "review", material
    task = plan.tasks[number - 1]
    material.update(id=number, task=task.model_dump(by_alias=True))
    if state.pending_fixes:
        material["round"] = state.repair_rounds + 1
        material["defects"] = [
            item.model_dump()
            for item in state.batches[-1].finding.defects
            if item.task_id == number
        ]
        return task.role, "repair", material
    return task.role, "test" if is_independent_test else "task", material


def _changes(
    state: TaskState, plan: TaskBreakdown, step: Step, report: Report
) -> dict[str, object]:
    """缺陷、旧测试归档、修复进度和计数每步只做一次条件写入。"""
    if isinstance(report, ReviewReport) and report.status == "defects":
        count = len(plan.developer_ids)
        tests = tuple(r for r in state.reports[count:] if isinstance(r, IndependentTestReport))
        batch = RepairBatch(passed_tests=tests, finding=report)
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
    state: TaskState,
    plan: TaskBreakdown,
    flow: DevelopmentFlow,
    recorder: TaskRecorder | None,
    invoke: Callable[[Role, Step, dict[str, object]], str],
    collect: Callable[[int | None, Report], None],
    request_id: str,
) -> Stop | None:
    for number, prior in _saved_reports(state, plan):
        collect(number, prior)
    while state.phase != "delivery":
        role, step, material = _next_step(state, plan)
        number = state.task_id
        if number is None:
            flow.start_review()
        else:
            flow.start_task(number)
        reply = invoke(role, step, material)
        report = read_report(reply, role, step, plan)
        if report is None:
            if recorder:
                recorder.save(status="unconfirmed", stop_reason="invalid_receipt")
            flow.stop("failed", Note.INVALID)
            return "error", "缺陷归属、执行回执或复用依据无效。请核查已有改动，勿自动重试。"
        collect(number, report)
        changes = _changes(state, plan, step, report)
        if not is_request_tracked(request_id):
            log_event("request.tracking.failed", "执行期间监测中断", level=logging.ERROR)
            if recorder:
                recorder.save(
                    status="unconfirmed",
                    stop_reason="monitor_interrupted",
                    interrupted_report=report,
                )
            return "error", "监测中断，执行结果未确认，勿自动重试。"
        if recorder:
            recorder.save(**changes)
            state = recorder.state
        else:
            state = state.model_copy(update=changes)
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
