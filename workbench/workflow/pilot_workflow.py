"""Pilot 的 LangChain 验收编排。"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from subprocess import TimeoutExpired

from langchain_core.runnables import RunnableBranch, RunnableLambda

from backend.config import get_development_settings
from workbench.logger import configure_llm_logging
from workbench.logger.llm_log import log_pilot_stage

from .intent.task_state import MonitoringInterruptedError, UnconfirmedResultError
from .pilot_developer import PilotDeveloperRun
from .pilot_native_run import PilotNativeRunError, preflight_pilot_tester, run_pilot_native_role
from .pilot_quality import (
    PilotQualityResult,
    _Diagnose,
    _Repair,
    _Tester,
    run_pilot_quality_loop,
)
from .pilot_review import (
    PilotReviewSnapshot,
    claim_pilot_review,
    find_pilot_review,
    record_pilot_review_returned,
    record_pilot_review_started,
)
from .pilot_submissions import require_pilot_host
from .pilot_test_checks import PilotApprovedCheck
from .task_store import TaskConflictError


@dataclass(frozen=True, slots=True)
class PilotWorkflowResult:
    """当前验收结果。审查完成后的最终交付仍由宿主签收。"""

    quality: PilotQualityResult
    review: PilotReviewSnapshot | None = None

    @property
    def status(self) -> str:
        if self.review is None:
            return self.quality.status
        if self.review.state in ("claimed", "started"):
            return "review_unknown"
        return f"review_{self.review.state}"


def _run_review(quality: PilotQualityResult, review_scope: str) -> PilotWorkflowResult:
    test = quality.test_run
    if test is None:
        raise TaskConflictError("独立测试通过状态缺少原测试调用")
    snapshot, created = claim_pilot_review(test)
    if not created:
        return PilotWorkflowResult(quality, snapshot)
    run = snapshot.run
    try:
        report = run_pilot_native_role(
            run.task_id,
            stage="reviewer",
            run=run,
            authorized=True,
            message=(
                f"同一候选树的宿主已核实全部批准检查通过：{', '.join(test.check_ids)}。\n"
                f"本轮已批准的目标与验收范围：\n{review_scope}"
            ),
            on_started=lambda: record_pilot_review_started(run),
        )
        snapshot = record_pilot_review_returned(run, report)
    except (
        MonitoringInterruptedError,
        PilotNativeRunError,
        TaskConflictError,
        TimeoutExpired,
        UnconfirmedResultError,
        ValueError,
    ):
        # 保留原认领，重新进入 Workflow 时只回查。
        latest = find_pilot_review(run.task_id)
        return PilotWorkflowResult(quality, latest or snapshot)
    return PilotWorkflowResult(quality, snapshot)


def run_pilot_workflow(
    *,
    developer_run: PilotDeveloperRun,
    checks: Sequence[PilotApprovedCheck],
    authorized: bool,
    tester_available: bool,
    developer_available: bool,
    review_scope: str,
    run_tester: _Tester,
    run_repair: _Repair,
    diagnose_failure: _Diagnose,
    preflight_tester: Callable[[], bool] | None = None,
) -> PilotWorkflowResult:
    """从可信宿主签收的开发回执推进到独测与只读审查。"""
    require_pilot_host()
    if authorized is not True or tester_available is not True or developer_available is not True:
        raise PermissionError("须先核实本轮 Pilot 验收授权及角色")
    if not isinstance(review_scope, str) or not review_scope.strip() or len(review_scope) > 4096:
        raise ValueError("须提供已批准的只读审查范围")
    configure_llm_logging(get_development_settings().logging)
    preflight = preflight_pilot_tester if preflight_tester is None else preflight_tester

    def quality(run: PilotDeveloperRun) -> PilotQualityResult:
        result = run_pilot_quality_loop(
            developer_run=run,
            checks=checks,
            authorized=authorized,
            tester_available=tester_available,
            developer_available=developer_available,
            run_tester=run_tester,
            run_repair=run_repair,
            diagnose_failure=diagnose_failure,
            preflight_tester=preflight,
            sandbox_mailbox=True,
        )
        if result.status == "preflight_blocked":
            log_pilot_stage("pilot.workflow.preflight.blocked", request_id=run.task_id)
        return result

    def needs_review(result: PilotQualityResult) -> bool:
        return result.status == "passed_waiting_review"

    def review(result: PilotQualityResult) -> PilotWorkflowResult:
        return _run_review(result, review_scope)

    chain = RunnableLambda(quality, name="pilot_quality") | RunnableBranch(
        (needs_review, RunnableLambda(review, name="pilot_read_only_review")),
        RunnableLambda(PilotWorkflowResult, name="pilot_report_stop"),
    )
    return chain.invoke(developer_run)
