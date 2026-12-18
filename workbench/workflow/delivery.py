"""从原任务的有效回执逐项核对。角色、日志或浏览器均不能代替入口确认。"""

from datetime import UTC, datetime
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from workbench.workflow.intent import ExecutionReport
from workbench.workflow.intent.intent_router import match_roles
from workbench.workflow.intent.task_state import TaskState
from workbench.workflow.intent.work_plan import IndependentTestReport


class DeliveryReceipt(BaseModel):
    """仅在入口已核对本次提交、全部开发项和测试项后写入。"""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid", hide_input_in_errors=True)
    revision: int = Field(ge=1)
    commit_id: str = Field(pattern=r"^[0-9a-f]{40}$")
    checked_ids: tuple[int, ...] = Field(min_length=2, max_length=16)
    confirmed_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))


type EvidenceGap = Literal["plan", "development", "repair", "testing", "review", "task"]


def delivery_gap(state: TaskState) -> EvidenceGap | None:
    """复用调度顺序及缺陷归属规则。旧数据缺少必要字段时仍可查看，但不能放行。"""
    plan = state.breakdown
    if (
        not plan
        or not plan.developer_ids
        or not state.decision
        or not state.document
        or state.document.verdict != "ready"
        or not plan.matches_roles(match_roles(state.decision), state.decision.optional_developers)
    ):
        return "plan"
    count = len(plan.developer_ids)
    if len(state.reports) < count or any(
        not isinstance(report, ExecutionReport)
        or report.status != "completed"
        or not report.handoff
        or not report.handoff.passed
        for report in state.reports[:count]
    ):
        return "development"
    if state.repair_rounds != len(state.batches) or any(
        batch.pending_ids(plan)
        or any(
            not fix.handoff or not fix.handoff.passed or not fix.handoff.root_cause
            for fix in batch.fixes
        )
        for batch in state.batches
    ):
        return "repair"
    if len(state.reports) != len(plan.tasks) or any(
        not isinstance(report, IndependentTestReport) or not report.passed
        for report in state.reports[count:]
    ):
        return "testing"
    if not state.review or state.review.status != "completed":
        return "review"
    if state.status != "completed" or state.phase != "delivery" or state.stop_reason:
        return "task"
    return None
