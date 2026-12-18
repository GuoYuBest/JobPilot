"""按原计划推进开发、独立测试、只读审查和有界修复。"""

import logging
import re
from collections.abc import Callable, Iterator
from typing import Literal

from workbench.agents import Role
from workbench.logger import is_request_tracked, log_event
from workbench.logger.workflow_progress import Note

from .development_flow import DevelopmentFlow
from .dispatch import DispatchRun
from .execution_report import CodeLocation, DevelopmentHandoff, ExecutionReport
from .task_state import RepairBatch, TaskRecorder, TaskState
from .work_plan import (
    DEVELOPERS,
    MAX_REPAIR_ROUNDS,
    IndependentTestReport,
    RequirementDocument,
    ReviewReport,
    TaskBreakdown,
)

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
            if role in DEVELOPERS and report.status == "completed":
                if not report.handoff or not report.handoff.passed:
                    raise ValueError("开发完成须提交已通过的针对性自检依据")
                if step == "repair" and not report.handoff.root_cause:
                    raise ValueError("修复完成须说明缺陷根因")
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


def _latest_handoffs(state: TaskState, plan: TaskBreakdown) -> dict[int, DevelopmentHandoff]:
    """按原调度顺序覆盖同一开发项，修复未给定位时也不沿用旧位置。"""
    developers = set(plan.developer_ids)
    latest: dict[int, DevelopmentHandoff] = {}
    for number, report in _saved_reports(state, plan):
        if number is None or number not in developers or not isinstance(report, ExecutionReport):
            continue
        if report.status == "completed" and report.handoff and report.handoff.passed:
            latest[number] = report.handoff
        else:
            latest.pop(number, None)
    return latest


def _location_hint(location: CodeLocation) -> dict[str, str]:
    """只交接定位凭据。由接收角色决定是否在本轮工具权限内核对。"""
    item = f"{location.path}:{location.symbol}"
    if location.line is not None:
        item += f"@{location.line}"
    hint = {"item": item}
    if location.interface is not None:
        hint["interface"] = location.interface
    return hint


def _add_locations(detail: dict[str, object], note: DevelopmentHandoff | None) -> None:
    """仅投递结构化定位线索，禁止混入结论、自检结果或复用记录。"""
    if note and note.locations:
        detail["locations"] = [_location_hint(item) for item in note.locations]


def _add_development_context(
    material: dict[str, object],
    state: TaskState,
    plan: TaskBreakdown,
    number: int,
    latest: dict[int, DevelopmentHandoff],
) -> None:
    """只引用同一任务已确认的直接前置结果和本项历次修复，当前缺陷单独完整传递。"""
    dependencies = plan.tasks[number - 1].depends_on
    if dependencies:
        sources = []
        for i in dependencies:
            if note := latest.get(i):
                source: dict[str, object] = {
                    "id": i,
                    "change": note.change,
                    "verification": note.verification,
                }
                _add_locations(source, note)
                sources.append(source)
        material["dependencies"] = sources
    history = []
    for index, batch in enumerate(state.batches, 1):
        targets = batch.finding.repair_ids(plan)
        for target, fix in zip(targets, batch.fixes, strict=False):
            if fix.status != "completed":
                continue
            if target == number:
                problems = [d.problem for d in batch.finding.defects if d.task_id == number]
                # 历史只供比对。保留完整问题，不把 32 条长描述再次全部塞进当前输入。
                shown: list[str] = []
                remaining = 1024
                for problem in problems:
                    if len(problem) > remaining:
                        break
                    shown.append(problem)
                    remaining -= len(problem)
                history.append(
                    {
                        "round": index,
                        "problems": shown,
                        "omitted": len(problems) - len(shown),
                        "fix": fix.handoff.model_dump(exclude={"locations"})
                        if fix.handoff
                        else None,
                    }
                )
    if history:
        material["repair_history"] = history


def _reference_goal(detail: dict[str, object], goal: str) -> None:
    """单项交付常将完整目标作为标题。仅在引用更短时替换完全相同的原文。"""
    if detail["title"] == goal and len(goal) > len("document.goal") + len("_ref"):
        del detail["title"]
        detail["title_ref"] = "document.goal"


def _execution_document(
    document: RequirementDocument,
    latest: dict[int, DevelopmentHandoff],
    selected: tuple[int, ...] = (),
) -> dict[str, object]:
    """只移动可核验格式的末尾定位行。正文和旧文档保持原样，位置不能授权读取。"""
    result = document.model_dump(exclude={"verdict", "questions"})
    lines = document.feasibility.split("\n")
    hints: list[tuple[str, CodeLocation]] = []
    while len(lines) > 1 and len(hints) < 3:
        fields = lines[-1].removesuffix("\r").split("|")
        if len(fields) not in (3, 4) or fields[0] not in ("实现", "调用", "用例"):
            break
        line = None
        if len(fields) == 4:
            if not re.fullmatch(r"[1-9][0-9]{0,9}", fields[3]):
                break
            line = int(fields[3])
        try:
            location = CodeLocation(path=fields[1], symbol=fields[2], line=line, interface=None)
        except ValueError:
            break
        hints.append((fields[0], location))
        lines.pop()
    if not hints:
        return result
    # 开发后行号可能变化，只对本角色实际获准接收的交接去重。
    seen = {(loc.path, loc.symbol) for note in latest.values() for loc in note.locations}
    locations = []
    for index, (kind, loc) in enumerate(reversed(hints), 1):
        if selected and index not in selected:
            continue
        key = (loc.path, loc.symbol)
        if key not in seen:
            locations.append({"kind": kind, **_location_hint(loc)})
            seen.add(key)
    result["feasibility"] = "\n".join(lines).removesuffix("\r")
    if locations:
        result["locations"] = locations
    return result


def _next_step(state: TaskState, plan: TaskBreakdown) -> tuple[Role, Step, dict[str, object]]:
    assert state.document is not None
    number = state.task_id
    # TaskState 仅允许 ready 且 questions 为空的文档进入执行。
    is_independent_test = number in plan.test_ids and bool(plan.developer_ids)
    visible = (
        plan.developer_ids
        if number is None or is_independent_test
        else plan.tasks[number - 1].depends_on
    )
    latest = (
        {i: note for i, note in _latest_handoffs(state, plan).items() if i in visible}
        if visible
        else {}
    )
    selected = plan.dispatch.assignment(number).locations if plan.dispatch else ()
    material: dict[str, object] = {
        "document": _execution_document(state.document, latest, selected)
    }
    if number is None or is_independent_test:
        criteria = {state.document.acceptance: "document.acceptance"}
        if number is not None:
            criteria.setdefault(plan.tasks[number - 1].acceptance, "task.acceptance")
        development = []
        for i in plan.developer_ids:
            item = plan.tasks[i - 1]
            detail: dict[str, object] = {"id": i, "title": item.title, "role": item.role}
            _reference_goal(detail, state.document.goal)
            _add_locations(detail, latest.get(i))
            if item.acceptance in criteria:
                detail["acceptance_ref"] = criteria[item.acceptance]
            else:
                detail["acceptance"] = item.acceptance
                criteria[item.acceptance] = f"T{i}.acceptance"
            development.append(detail)
        material["development"] = development
    if number is None:
        return Role.CODE_REVIEWER, "review", material
    task = plan.tasks[number - 1]
    task_data = task.model_dump(by_alias=True)
    _reference_goal(task_data, state.document.goal)
    if task.acceptance == state.document.acceptance:
        del task_data["acceptance"]
        task_data["acceptance_ref"] = "document.acceptance"
    material.update(id=number, task=task_data)
    if task.role in DEVELOPERS:
        _add_development_context(material, state, plan, number, latest)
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
    invoke: Callable[[Role, Step, dict[str, object], TaskState], str],
    collect: Callable[[int | None, Report], None],
    request_id: str,
    runs: list[DispatchRun],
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
        reply = invoke(role, step, material, state)
        report = read_report(reply, role, step, plan)
        if report is None:
            if recorder:
                recorder.save(
                    status="unconfirmed", stop_reason="invalid_receipt", dispatch_runs=tuple(runs)
                )
            flow.stop("failed", Note.INVALID)
            return "error", "缺陷归属、执行回执、自检或复用依据无效。请核查已有改动，勿自动重试。"
        collect(number, report)
        changes = _changes(state, plan, step, report)
        changes["dispatch_runs"] = tuple(runs)
        if not is_request_tracked(request_id):
            log_event("request.tracking.failed", "执行期间监测中断", level=logging.ERROR)
            if recorder:
                recorder.save(
                    status="unconfirmed",
                    stop_reason="monitor_interrupted",
                    interrupted_report=report,
                    dispatch_runs=tuple(runs),
                )
            return "error", "监测中断，执行结果未确认，勿自动重试。"
        if recorder:
            recorder.save(**changes)
            state = recorder.state
        else:
            state = state.model_copy(update=changes)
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
