"""提交前由原宿主显式核对参与者、签收原件和工作树，不登记交付。"""

from collections.abc import Sequence
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt

from workbench.agents.pilot_developer import PilotRunId
from workbench.agents.pilot_tester import PilotCandidateTree

from .pilot_acceptance import acceptance_evidence, check_coverage
from .pilot_codex import is_codex_candidate
from .pilot_developer import PilotDeveloperRun
from .pilot_quality import _verify_tested_tree
from .pilot_review import _get_review, verify_review_before_delivery
from .pilot_submissions import get_pilot_owner, has_recorded_submission, require_pilot_host
from .pilot_test_checks import PilotApprovedCheck, verify_pilot_check_plan
from .pilot_tester import _read_run
from .task_store import TaskConflictError, read_store_snapshot


class DeliveryExecution(BaseModel):
    """只接收宿主从可信来源核实的全部执行者及同一事件序列中的开始、签收顺序。"""

    model_config = ConfigDict(
        frozen=True,
        strict=True,
        extra="forbid",
        revalidate_instances="always",
        hide_input_in_errors=True,
    )
    task_id: PilotRunId
    call_id: PilotRunId
    candidate_tree: PilotCandidateTree
    actor_ids: frozenset[UUID] = Field(min_length=1)
    started_order: NonNegativeInt
    finished_order: NonNegativeInt


def verify_delivery(
    run: PilotDeveloperRun,
    *,
    direct: bool,
    checks: Sequence[PilotApprovedCheck],
    developer: DeliveryExecution,
    tester: DeliveryExecution,
    reviewer: DeliveryExecution,
) -> None:
    """核对本次待提交候选。身份和时序必须由宿主独立核实，不能取自角色报告。"""
    require_pilot_host()
    owner = get_pilot_owner()
    stages = (developer, tester, reviewer)
    if not isinstance(run, PilotDeveloperRun) or not all(
        isinstance(stage, DeliveryExecution) for stage in stages
    ):
        raise ValueError("须提供原开发调用及宿主核实的三段执行记录")
    records = tuple(DeliveryExecution.model_validate(stage) for stage in stages)
    developer, tester, reviewer = records
    calls = {stage.call_id for stage in records}
    participants: set[UUID] = set()
    last = -1
    for stage in records:
        if stage.task_id != run.task_id or stage.candidate_tree != developer.candidate_tree:
            raise TaskConflictError("执行记录须属于同一任务和候选树")
        if not last < stage.started_order < stage.finished_order:
            raise TaskConflictError("须先完成开发，独测签收后再开始只读审查")
        last = stage.finished_order
        if not participants.isdisjoint(stage.actor_ids) or any(
            not actor.int or actor.hex in calls or actor.hex == run.task_id
            for actor in stage.actor_ids
        ):
            raise TaskConflictError("开发、独测及只读审查须有独立且可核实的执行者身份")
        participants.update(stage.actor_ids)

    approved = tuple(checks)
    with read_store_snapshot() as db:
        if db is None or not has_recorded_submission(db, run.task_id, owner):
            raise PermissionError("无法核实原交付宿主")
        if is_codex_candidate(db, run.task_id) is not direct:
            raise TaskConflictError("缺少宿主指定开发路径的候选原件")
        test = _read_run(db, run.task_id)
        review = _get_review(db, run.task_id)
        if (
            test is None
            or review is None
            or len(calls) != 3
            or developer.call_id != run.call_id
            or test.run.developer_call_id != run.call_id
            or test.run.candidate_tree != developer.candidate_tree
            or test.run.call_id != tester.call_id
            or review.run.call_id != reviewer.call_id
        ):
            raise TaskConflictError("当前候选的开发、独测或审查原件缺失或调用不符")
        verify_pilot_check_plan(test.run, approved)
        verify_review_before_delivery(db, run)
        if not acceptance_evidence(db, test.run, delivery=True):
            raise TaskConflictError("缺少可核实的逐项验收证据")
        check_coverage(db, run.task_id, approved)
        _verify_tested_tree(db, test.run)
