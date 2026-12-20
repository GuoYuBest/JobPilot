"""只投影已配对的角色回执。证据和缺陷归属不代表辅助决策的对错。"""

from workbench.workflow.delivery import delivery_gap
from workbench.workflow.intent.dispatch import DispatchRun
from workbench.workflow.intent.task_state import Report, TaskState
from workbench.workflow.intent.work_plan import IndependentTestReport, ReviewReport

from .session import alias


def _project_proof(run: DispatchRun) -> dict[str, object] | None:
    proof = run.proof
    if not proof or not proof.is_confirmed:
        return {"is_confirmed": False} if proof else None
    return {
        "is_confirmed": True,
        "has_verified": proof.has_verified,
        "tests_passed": proof.tests_passed,
        "has_test_failure": proof.has_test_failure,
        "failed": proof.failed,
        "changes": proof.changes,
        "diff_read": proof.diff_read,
        "review_complete": proof.review_complete,
        "changed_paths": [alias(f"{run.agent_call_id}:path:{p}") for p in proof.changed_paths]
        if run.agent_call_id
        else None,
        "verified_targets": [alias(f"{run.agent_call_id}:path:{p}") for p in proof.verified_targets]
        if run.agent_call_id
        else None,
    }


def _project_defects(run: DispatchRun, report: ReviewReport) -> list[dict[str, object]]:
    if not run.agent_call_id:
        return [{"task_id": defect.task_id} for defect in report.defects]
    return [
        {
            "task_id": defect.task_id,
            "problem": alias(f"{run.agent_call_id}:problem:{defect.problem}"),
            "evidence": alias(f"{run.agent_call_id}:evidence:{defect.evidence}"),
        }
        for defect in report.defects
    ]


def _project_receipt(
    run: DispatchRun, report: Report, call: str | None, cycle: int
) -> dict[str, object]:
    receipt: dict[str, object] = {
        "call": call,
        "task_id": run.task_id,
        "role": run.role.value,
        "phase": run.phase,
        "round": cycle,
        "status": report.status,
        "proof": _project_proof(run),
        "eligible_reads": run.eligible_reads,
        "reused_reads": run.reused_reads,
    }
    for name, counts in (
        ("read_stats", run.read_stats),
        ("read_quality", run.read_quality),
        ("read_recovery", run.read_recovery),
        ("read_followup", run.read_followup),
    ):
        if counts is not None:
            receipt[name] = {k: v for k, v in counts if type(v) is int}
    if isinstance(report, IndependentTestReport):
        receipt["passed"] = report.passed
    elif isinstance(report, ReviewReport):
        receipt["review"] = report.status
    else:
        if report.handoff:
            receipt["self_check_passed"] = report.handoff.passed
        if run.phase == "repair":
            receipt["has_root_cause"] = bool(report.handoff and report.handoff.root_cause)
    return receipt


def project_feedback(state: TaskState, *, start: int) -> dict[str, object]:
    """遍历完整回执确定批次和原调用。只输出 start 起新增的回执和返修关联。"""
    if type(start) is not int or not 0 <= start <= len(state.dispatch_runs):
        raise ValueError("采集批次起点无效")
    runs = state.receipt_runs()
    receipts: list[dict[str, object]] = []
    corrections: list[dict[str, object]] = []
    result: dict[str, object] = {
        "delivery_gap": delivery_gap(state),
        "receipts_matched": bool(runs) and all(run.agent_call_id for run in runs),
        "receipts": receipts,
        "corrections": corrections,
    }
    if not runs:
        return result

    # 起点包含规划调用，receipt_runs 只含执行、测试、返修和审查。
    previous_count = sum(
        run.phase not in ("document", "breakdown") for run in state.dispatch_runs[:start]
    )
    original: dict[int, str | None] = {}
    previous: dict[int, str | None] = {}
    cycle = 0
    finding_call = None
    finding_phase = None
    defects: list[dict[str, object]] = []
    for index, (run, (number, report)) in enumerate(zip(runs, state.saved_reports(), strict=True)):
        call = alias(run.agent_call_id) if run.agent_call_id else None
        is_new = index >= previous_count
        if is_new:
            receipts.append(_project_receipt(run, report, call, cycle))
        if isinstance(report, ReviewReport) and report.status == "defects":
            finding_call, finding_phase = call, run.phase
            defects = _project_defects(run, report)
            if is_new:
                receipts[-1]["defects"] = defects
            cycle += 1
        elif run.phase == "task" and number is not None:
            original[number] = previous[number] = call
        elif run.phase == "repair" and number is not None:
            targets = [defect for defect in defects if defect["task_id"] == number]
            if is_new and targets and all((call, finding_call, original[number], previous[number])):
                corrections.append(
                    {
                        "task_id": number,
                        "round": cycle,
                        "original_call": original[number],
                        "previous_call": previous[number],
                        "finding_call": finding_call,
                        "finding_phase": finding_phase,
                        "repair_call": call,
                        "defects": targets,
                    }
                )
            previous[number] = call
    return result
