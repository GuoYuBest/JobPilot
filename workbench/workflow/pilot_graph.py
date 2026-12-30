"""Pilot 验收状态图。只编排本次宿主已批准的步骤，不持有角色权限。"""

from collections.abc import Callable
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from .pilot_developer import PilotDeveloperRun
from .pilot_quality import PilotQualityResult, PreparedTest, QualitySteps
from .pilot_review import PilotReviewRetry
from .pilot_state import read_pilot_state, save_preflight
from .pilot_tester import PilotTesterSnapshot, describe_test_block
from .pilot_workflow import PilotWorkflowResult, _AuditRepair, _repair_review_defect
from .task_store import TaskConflictError


class _Flow(TypedDict):
    run: PilotDeveloperRun
    next_node: str


def run_quality_graph(
    initial: PilotDeveloperRun,
    steps: QualitySteps,
    *,
    review: Callable[[PilotQualityResult], PilotWorkflowResult] | None = None,
    audit_repair: _AuditRepair | None = None,
    review_retry: PilotReviewRetry | None = None,
) -> PilotWorkflowResult:
    """图中只传递调用标识和路由。原生句柄、原始回执和回调仅在本次调用内使用。"""
    prepared: PreparedTest | None = None
    failure: PilotTesterSnapshot | None = None
    result: PilotWorkflowResult | None = None

    def stop(quality: PilotQualityResult) -> _Flow:
        nonlocal result
        result = PilotWorkflowResult(quality)
        return _Flow(run=quality.developer_run, next_node=END)

    def restore(state: _Flow) -> _Flow:
        nonlocal prepared
        run = state["run"]
        saved = read_pilot_state(run)
        if (
            saved.developer_status != "ready"
            or saved.is_direct != steps.direct
            or not saved.candidate_tree
        ):
            raise TaskConflictError("验收阶段或开发方式已变化")
        if review_retry is not None and run == initial:
            if not saved.test or saved.test.state != "passed":
                raise TaskConflictError("续审须对应已通过的原独测，不重新派发独测")
        prepared = PreparedTest(saved.test, saved.candidate_tree)
        if saved.test and not (run == initial and steps.retry):
            # 沿用原回执核验树和清单。已有调用且未申请续测时，不进入执行节点。
            return after_test(run, steps.test(run, prepared))
        return _Flow(run=run, next_node="preflight")

    def preflight(state: _Flow) -> _Flow:
        run = state["run"]
        if prepared is None or prepared.tree is None:
            raise TaskConflictError("预检缺少原候选")
        checked = steps.preflight(run)
        if isinstance(checked, PilotQualityResult):
            if prepared.snapshot is None:
                reason = describe_test_block(checked.test_results or (), checked.preflight_reason)
                save_preflight(run, prepared.tree, steps.checks, reason)
            return stop(checked)
        if checked.snapshot != prepared.snapshot or (
            checked.tree and checked.tree != prepared.tree
        ):
            raise TaskConflictError("预检期间独测调用或候选发生变化")
        if prepared.snapshot is None:
            save_preflight(run, prepared.tree, steps.checks, None)
        return _Flow(run=run, next_node="tester")

    def tester(state: _Flow) -> _Flow:
        if prepared is None:
            raise TaskConflictError("独测缺少本轮预检")
        run = state["run"]
        return after_test(run, steps.test(run, prepared))

    def after_test(
        run: PilotDeveloperRun, tested: PilotTesterSnapshot | PilotQualityResult
    ) -> _Flow:
        nonlocal failure, result
        if isinstance(tested, PilotTesterSnapshot):
            failure = tested
            return _Flow(run=run, next_node="repair")
        if tested.status != "passed_waiting_review" or review is None:
            return stop(tested)
        result = PilotWorkflowResult(tested)
        return _Flow(run=run, next_node="review")

    def audit(state: _Flow) -> _Flow:
        nonlocal result
        if review is None or result is None or result.quality.status != "passed_waiting_review":
            raise TaskConflictError("只读审查缺少原独测签收")
        result = review(result.quality)
        can_repair = (
            not steps.direct
            and not result.is_retry_replay
            and result.review is not None
            and result.review.state == "defects"
            and result.review.defect is not None
        )
        return _Flow(run=state["run"], next_node="repair" if can_repair else END)

    def repair(state: _Flow) -> _Flow:
        nonlocal result, failure
        if steps.direct:
            raise TaskConflictError("直连候选不得启动原生返修")
        if failure is not None:
            repaired = steps.repair(state["run"], failure)
            failure = None
        elif result and audit_repair is not None:
            repaired = _repair_review_defect(result, audit_repair)
        else:
            raise TaskConflictError("缺少同一调用的返修依据")
        if isinstance(repaired, PilotQualityResult):
            previous = result.review if result and repaired.test_run else None
            result = PilotWorkflowResult(repaired, previous)
            return _Flow(run=repaired.developer_run, next_node=END)
        result = None
        return _Flow(run=repaired, next_node="restore")

    def route(state: _Flow) -> str:
        return state["next_node"]

    graph = StateGraph(_Flow)
    graph.add_edge(START, "restore")
    graph.add_node("restore", restore)
    graph.add_conditional_edges("restore", route, ["preflight", "review", "repair", END])
    graph.add_node("preflight", preflight)
    graph.add_conditional_edges("preflight", route, ["tester", END])
    graph.add_node("tester", tester)
    graph.add_conditional_edges("tester", route, ["review", "repair", END])
    graph.add_node("review", audit)
    graph.add_conditional_edges("review", route, ["repair", END])
    graph.add_node("repair", repair)
    graph.add_conditional_edges("repair", route, ["restore", END])
    graph.compile().invoke(_Flow(run=initial, next_node="restore"))
    if result is None:
        raise TaskConflictError("验收图缺少终态回执")
    return result
