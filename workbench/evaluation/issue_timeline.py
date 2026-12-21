"""从已核验的评测快照和监测事件提取问题，不从工具完成事件推断测试通过。"""

from collections.abc import Iterable, Iterator

from workbench.monitor.backend.monitor_events import MonitorEvent
from workbench.workflow.intent.execution_report import CodeLocation, ExecutionReport
from workbench.workflow.intent.task_state import TaskState
from workbench.workflow.intent.work_plan import IndependentTestReport, ReviewReport
from workbench.workflow.task_store import DevelopmentTask

from .issue_records import Finding, Observation, Timeline

_SIGNALS = {
    "material.reread",
    "material.diff_reread",
    "retrieval.reread",
    "agent.defects",
    "agent.defects.repeated",
    "agent.repair.limit",
    "request.paused",
    "tool.unconfirmed",
    "codex.timeout",
    "agent.empty",
    "stream.warning",
    "retrieval.fallback",
}
_CONTEXT = {
    "request.resumed",
    "request.finished",
    "agent.repair.completed",
    "execution.report",
}
_CHECKS = {"file_change", "verify_python", "run_tests", "run_lint", "type_check", "check_diff"}


def _locations(items: tuple[CodeLocation, ...]) -> tuple[str, ...]:
    return tuple(
        f"{item.path}:{item.symbol}"
        + (f":{item.line}" if item.line else "")
        + (f"-{item.end_line}" if item.end_line else "")
        for item in items
    )


def _findings(state: TaskState) -> Iterator[Finding]:
    # 最后一次返修可能没有有效回执。不能依赖整组 receipt_runs 配齐才保存前序缺陷。
    batch = 0
    for number, report in state.saved_reports():
        if isinstance(report, ReviewReport) and report.status == "defects":
            batch += 1
            for defect in report.defects:
                yield Finding(
                    source="test" if isinstance(report, IndependentTestReport) else "review",
                    task_id=defect.task_id,
                    batch=batch,
                    message=defect.problem,
                    evidence=defect.evidence,
                    locations=_locations(defect.locations),
                )
        elif report.status in ("failed", "blocked"):
            yield Finding(source="failure", task_id=number, message=report.message)
        elif batch and isinstance(report, ExecutionReport) and report.handoff:
            yield Finding(
                source="repair",
                task_id=number,
                batch=batch,
                message=report.message,
                evidence=report.handoff.root_cause,
                locations=_locations(report.handoff.locations),
            )


def _is_signal(row: MonitorEvent) -> bool:
    return (
        row.event in _SIGNALS
        or row.event.startswith("agent.review.")
        or row.event.endswith((".failed", ".invalid", ".blocked", ".error", "_failed"))
        or row.level in ("ERROR", "CRITICAL")
        or row.status in ("error", "failed", "blocked", "unavailable")
    )


def build_timeline(
    task: DevelopmentTask, events: Iterable[MonitorEvent | None], build: str | None
) -> Timeline:
    """保留日志原顺序和重复发生的线索。缺少日志仍可回查任务中的独立结论。"""
    if not task.is_evaluation:
        raise ValueError("只接受评测任务快照")
    findings = tuple(_findings(task.state))
    runs = {r.agent_call_id: r for r in task.state.dispatch_runs if r.agent_call_id}
    selected: list[Observation] = []
    gaps: set[str] = set()
    if task.state.interrupted_report is not None:
        # 中断时暂存的回执未签收，不能当作正式结论。
        gaps.add("interrupted_report")
    has_issue = bool(findings)
    first = last = ""
    for row in events:
        if row is None:
            if last and last not in ("request.finished", "request.paused"):
                gaps.add("damaged_log")
            continue
        if row.request_id != task.request_id:
            continue
        first = first or row.event
        last = row.event
        if row.event == "request.started":
            if not build or not row.build_id:
                gaps.add("missing_build")
            elif build != row.build_id:
                raise ValueError("监测版本与评测度量不一致")
        tool = row.tool_name or row.tool
        if _is_signal(row):
            has_issue = True
        elif row.event not in _CONTEXT and not (row.event == "tool.completed" and tool in _CHECKS):
            continue
        run = runs.get(row.agent_call_id) if row.agent_call_id else None
        if run and row.role != run.role:
            raise ValueError("监测角色与调度记录不一致")
        if row.role and run is None:
            gaps.add("unmatched_call")
        selected.append(
            Observation(
                event=row.event,
                timestamp=row.timestamp,
                role=row.role.value if row.role else None,
                phase=run.phase if run else None,
                agent_call_id=row.agent_call_id,
                item_id=row.item_id,
                tool=tool,
                status=row.status,
                reason=row.failure_reason,
                after_tokens=row.after_tokens,
            )
        )
    if not first:
        gaps.add("missing_log")
    else:
        if first != "request.started":
            gaps.add("missing_start")
        paused = last == "request.paused" and task.state.status == "waiting_confirmation"
        if last != "request.finished" and not paused:
            gaps.add("missing_end")
    return Timeline(
        events=tuple(selected) if has_issue else (),
        findings=findings,
        gaps=tuple(sorted(gaps)),
    )
