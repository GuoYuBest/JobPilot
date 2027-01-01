"""工作台 Pilot 入口及旧任务的历史读取兼容接口。"""

from asyncio import CancelledError
from collections.abc import Callable
from contextlib import nullcontext
from sqlite3 import Error as SQLiteError
from subprocess import CalledProcessError, TimeoutExpired
from threading import Lock
from time import perf_counter
from typing import Literal

from langchain_core.globals import get_debug, get_verbose
from langsmith import tracing_context
from pydantic import TypeAdapter, ValidationError

from backend.config import (
    DevelopmentSnapshot,
    capture_development_snapshot,
    use_development_snapshot,
)
from workbench.agents import Role
from workbench.agents.pilot import PilotDecision, PilotTaskId
from workbench.agents.pilot_manager import PilotManagerReport
from workbench.agents.role_agents import get_agent, invoke_role
from workbench.context.project_context import ProjectContext
from workbench.logger import (
    agent_call_context,
    configure_llm_logging,
    is_request_tracked,
    log_event,
    request_context,
)
from workbench.logger.llm_log import PILOT_REQUEST_ID, log_pilot_stage
from workbench.models.agent_runtime import (
    AgentModel,
    AgentProvider,
    PilotConfiguration,
    agent_session,
)
from workbench.models.material_selection import use_gemma_material
from workbench.workflow.intent import RouteResult
from workbench.workflow.intent.output_schema import parse_role_output
from workbench.workflow.intent.task_state import (
    MonitoringInterruptedError,
    TaskCancelledError,
    TaskPersistenceError,
    UnconfirmedResultError,
)

from .agent_settings import get_task_agent_settings
from .chat_request import ChatRequest
from .pilot_developer import (
    PilotDeveloperRun,
    PilotDevelopmentHandoff,
    claim_pilot_developer,
    find_pilot_developer_run,
    launch_check,
    parse_pilot_developer_plan,
    preflight_pilot_development,
    record_pilot_developer_stage,
    record_pilot_manager_review_failure,
    reserve_direct_route,
    reserve_pilot_manager_review,
    save_pilot_developer_review,
)
from .pilot_developer import verify_pilot_developer_launch as _verify_pilot_developer_launch
from .pilot_mixed_repair import MixedVerification
from .pilot_repair import (
    PilotRepairReview,
    find_pilot_repair_history,
    record_pilot_repair_decision,
    reserve_pilot_repair,
)
from .pilot_repair import claim_pilot_repair as _claim_pilot_repair
from .pilot_review import PilotReviewRun, PilotReviewSnapshot
from .pilot_state import PilotState, read_pilot_state
from .pilot_submissions import (
    PilotSubmission,
    get_pilot_owner,
    read_pilot_submission,
    record_pilot_planning_status,
    require_pilot_host,
    require_pilot_submission_owner,
    reserve_pilot_submission,
    validate_submission_id,
)
from .pilot_supplement import CoverageReview
from .pilot_tester import (
    PilotTesterRun,
    PilotTesterSnapshot,
    claim_pilot_tester,
    find_pilot_test_progress,
    find_pilot_tester_run,
    record_pilot_tester_stage,
)
from .request_logging import development_build_id as development_build_id
from .task_decisions import DecisionDeniedError, TaskDecision
from .task_store import (
    DevelopmentTask,
    TaskConflictError,
    TaskSession,
    get_development_task,
    list_development_task_ids,
)

__all__ = [
    "ChatRequest",
    "DevelopmentTask",
    "PilotDevelopmentHandoff",
    "PilotDeveloperRun",
    "PilotState",
    "PilotSubmission",
    "PilotTesterRun",
    "PilotTesterSnapshot",
    "TaskDecision",
    "begin_pilot_planning",
    "claim_pilot_developer",
    "claim_pilot_repair",
    "claim_pilot_tester",
    "decide_development_task",
    "find_pilot_developer_run",
    "find_pilot_repair_history",
    "find_pilot_submission",
    "find_pilot_test_progress",
    "find_pilot_tester_run",
    "get_development_task",
    "list_development_task_ids",
    "preflight_pilot_development",
    "read_pilot_state",
    "record_pilot_codex_stage",
    "record_pilot_developer_stage",
    "record_pilot_tester_stage",
    "resume_development",
    "review_pilot_audit_defect",
    "review_pilot_manager",
    "review_pilot_mixed_repair",
    "review_pilot_test_failure",
    "run_development",
    "run_pilot",
    "verify_pilot_developer_launch",
]

_lock = Lock()
_PILOT_TASK_ID = TypeAdapter(PilotTaskId)
type _CodexStage = Literal["started", "completed", "blocked", "failed", "interrupted"]
type _ManagerOutcome = Literal["failed", "interrupted"]
LEGACY_WORKFLOW_RETIRED = "旧工作台开发流程已退役。历史任务仍可查询。"


class _DevelopmentService:
    def __init__(self) -> None:
        self.model = AgentModel(role=Role.PILOT, cache=False)


_service: _DevelopmentService | None = None


def _get_service() -> _DevelopmentService:
    global _service
    with _lock:
        if _service is None:
            _service = _DevelopmentService()
        return _service


def run_pilot(text: str, *, task_id: str) -> PilotDecision:
    """显式请求 Pilot 给出决策建议，宿主不执行建议中的动作。"""
    return _invoke_pilot(text, task_id=task_id)


def verify_pilot_developer_launch(*, run: PilotDeveloperRun, authorized: bool) -> tuple[str, ...]:
    """为未定制角色的桌面按名启动提供写入清单。"""
    from .pilot_native_run import require_unconfigured_native_launch

    paths = _verify_pilot_developer_launch(run=run, authorized=authorized)
    with launch_check(run.task_id, "settings"):
        require_unconfigured_native_launch(run.task_id, "developer")
    return paths


def begin_pilot_planning(
    text: str, *, task_id: str, submission_id: str
) -> PilotDecision | PilotSubmission:
    """仅首次登记启动规划，重复提交只返回原任务查询凭据。"""
    if not isinstance(task_id, str) or not PILOT_REQUEST_ID.fullmatch(task_id):
        raise ValueError("原生规划需使用宿主新建的 UUID 编号")
    validate_submission_id(submission_id)
    snapshot = _validate_pilot_call(text)
    owner = get_pilot_owner()
    with use_development_snapshot(snapshot):
        existing = reserve_pilot_submission(owner, submission_id, task_id)
    if existing is not None:
        return existing
    try:
        decision = _invoke_pilot(
            text, task_id=task_id, planning_request_id=task_id, snapshot=snapshot
        )
    except (MonitoringInterruptedError, TaskCancelledError, UnconfirmedResultError, TimeoutExpired):
        raise
    except Exception as error:
        try:
            record_pilot_planning_status(owner, task_id, "failed")
        except (OSError, SQLiteError, TaskConflictError):
            error.add_note("Pilot 规划失败状态未确认登记")
        raise
    record_pilot_planning_status(owner, task_id, "decision_recorded", decision=decision)
    return decision


def find_pilot_submission(*, submission_id: str) -> PilotSubmission | None:
    """只读查询原会话登记，缺失返回空且不启动模型。"""
    require_pilot_host()
    validate_submission_id(submission_id)
    return read_pilot_submission(get_pilot_owner(), submission_id)


def review_pilot_manager(
    text: str,
    *,
    dispatch: PilotDecision,
    report: str | None,
    manager_outcome: _ManagerOutcome | None = None,
) -> PilotDecision:
    """在桌面宿主核对原生子线程后，请 Pilot 评阅同一任务的规划回执。"""
    if (
        not isinstance(dispatch, PilotDecision)
        or dispatch.action != "plan"
        or not PILOT_REQUEST_ID.fullmatch(dispatch.task_id)
    ):
        raise ValueError("须提供本轮 Pilot 的规划决定")
    require_pilot_host()
    require_pilot_submission_owner(dispatch.task_id)
    if manager_outcome is not None and (
        report is not None or manager_outcome not in ("failed", "interrupted")
    ):
        raise ValueError("项目经理运行失败或中断须由宿主确认且无规划回执")
    try:
        manager = _parse_pilot_manager(report, dispatch.task_id)
    except ValueError as error:
        configure_llm_logging(capture_development_snapshot().development.logging)
        try:
            log_pilot_stage("pilot.manager.invalid", request_id=dispatch.task_id)
        except RuntimeError:
            error.add_note("项目经理回执校验事件未确认写入")
        raise

    allowed = {"stop"}
    if manager is not None:
        from .pilot_native_run import verify_pilot_manager_settings

        verify_pilot_manager_settings(dispatch.task_id, report)
        if manager.status in ("ready", "clarify"):
            allowed.add("clarify")
        if manager.status == "ready":
            allowed.add("finish")
    snapshot = _validate_pilot_call(text)
    reserve_pilot_manager_review(dispatch)
    try:
        decision = _invoke_pilot(
            text,
            task_id=dispatch.task_id,
            planning_request_id=dispatch.task_id,
            manager=manager,
            manager_outcome=manager_outcome,
            allowed_actions=frozenset(allowed),
            snapshot=snapshot,
        )
    except (TaskPersistenceError, UnconfirmedResultError):
        # 两者都是 RuntimeError，无法核实回执时保留原认领。
        raise
    except (ValueError, CalledProcessError, RuntimeError) as error:
        try:
            record_pilot_manager_review_failure(dispatch)
        except (OSError, SQLiteError, TaskConflictError):
            error.add_note("Pilot 复核失败状态未确认登记")
        raise
    save_pilot_developer_review(decision, manager, dispatch=dispatch)
    return decision


def review_pilot_test_failure(
    *,
    test_run: PilotTesterRun,
    diagnosis: str,
    authorized: bool,
    execution_stopped: bool,
    require_failed_candidate: bool = False,
) -> PilotDecision:
    """原宿主确认有代码缺陷后，只让总控评阅这次失败一次。"""
    snapshot = _validate_pilot_call(diagnosis)
    review = reserve_pilot_repair(
        test_run,
        diagnosis=diagnosis,
        authorized=authorized,
        execution_stopped=execution_stopped,
        require_failed_candidate=require_failed_candidate,
    )
    return _decide_pilot_repair(review, snapshot)


def review_pilot_audit_defect(
    *,
    test_run: PilotTesterRun,
    review_run: PilotReviewRun,
    authorized: bool,
    execution_stopped: bool,
) -> PilotDecision:
    """就原候选已签收且可定位的独立审查缺陷咨询 Pilot。"""
    snapshot = _validate_pilot_call("核对只读审查缺陷")
    if not isinstance(review_run, PilotReviewRun):
        raise ValueError("须提供原只读审查调用")
    review = reserve_pilot_repair(
        test_run,
        authorized=authorized,
        execution_stopped=execution_stopped,
        audit_run=review_run,
    )
    return _decide_pilot_repair(review, snapshot)


def review_pilot_mixed_repair(
    *,
    test_run: PilotTesterRun,
    review: PilotReviewSnapshot,
    coverage: CoverageReview,
    expected_assertions: dict[tuple[str, str], str],
    originals_verified: bool,
    authorized: bool,
    execution_stopped: bool,
) -> PilotDecision:
    """原宿主显式核对混合原件及全部缺测场景后，单独提交同号裁决。"""
    snapshot = _validate_pilot_call("核对混合审查的缺陷及缺测场景")
    if originals_verified is not True:
        raise PermissionError("须由原宿主核实混合审查原件")
    if (
        not isinstance(review, PilotReviewSnapshot)
        or review.state != "blocked"
        or review.retry_of
        or review.block_reason
        or review.defect
        or not review.block_detail
        or review.block_detail.category != "mixed"
        or not isinstance(coverage, CoverageReview)
    ):
        raise ValueError("须提供当前受阻的混合初审和逐项缺测核对")
    verification = MixedVerification(
        originals_verified=originals_verified, detail=review.block_detail, coverage=coverage
    )
    request = reserve_pilot_repair(
        test_run,
        authorized=authorized,
        execution_stopped=execution_stopped,
        audit_run=review.run,
        verification=verification,
        expected_assertions=expected_assertions,
    )
    return _decide_pilot_repair(request, snapshot)


def _decide_pilot_repair(review: PilotRepairReview, snapshot: DevelopmentSnapshot) -> PilotDecision:
    task_id = review.test_run.task_id
    source = "只读审查" if review.audit_run else "独测失败"
    if review.mixed:
        source = "混合审查的全部缺陷和缺测场景（须同时修复与补测）"
    decision = _invoke_pilot(
        f"根据本轮{source}和宿主核实的缺陷判断是否返修。缺陷证据不足时停止。",
        task_id=task_id,
        planning_request_id=task_id,
        allowed_actions=frozenset({"repair", "stop"}),
        repair=review,
        snapshot=snapshot,
    )
    record_pilot_repair_decision(review, decision)
    if decision.action == "stop":
        log_pilot_stage("pilot.repair.stopped", request_id=task_id)
    return decision


def claim_pilot_repair(
    *,
    test_run: PilotTesterRun,
    authorized: bool,
    role_available: bool,
    decision: PilotDecision | None = None,
) -> PilotDeveloperRun:
    """认领同任务的一轮返修，真正启动角色仍由原宿主核实。"""
    configure_llm_logging(capture_development_snapshot().development.logging)
    run = _claim_pilot_repair(
        decision=decision, test_run=test_run, authorized=authorized, role_available=role_available
    )
    history = find_pilot_repair_history(task_id=run.task_id)
    round_number = next(item.round_number for item in history if item.repair_call_id == run.call_id)
    event = ("pilot.repair.1.claimed", "pilot.repair.2.claimed", "pilot.repair.3.claimed")[
        round_number - 1
    ]
    log_pilot_stage(event, request_id=run.task_id)
    return run


def _parse_pilot_manager(report: str | None, task_id: str) -> PilotManagerReport | None:
    if report is None:
        return None
    manager = parse_pilot_developer_plan(report)
    if manager.task_id != task_id:
        raise ValueError("项目经理规划回执的任务编号不一致")
    if len(set(manager.acceptance)) != len(manager.acceptance):
        raise ValueError("项目经理规划回执验收项重复")
    return manager


def record_pilot_codex_stage(
    *,
    decision: PilotDecision,
    status: _CodexStage,
    authorized: bool,
    manager_report: str | None = None,
    handoff: PilotDevelopmentHandoff | None = None,
) -> None:
    """由核对本轮写入授权且已实际接手的原聊天桌面宿主记录当前阶段。"""
    require_pilot_host()
    if (
        not isinstance(decision, PilotDecision)
        or decision.action != "finish"
        or not PILOT_REQUEST_ID.fullmatch(decision.task_id)
    ):
        raise ValueError("桌面 Codex 须核对同次规划复核和本轮开发授权")
    with launch_check(decision.task_id, "permission") if status == "started" else nullcontext():
        if authorized is not True:
            raise ValueError("桌面 Codex 须核对同次规划复核和本轮开发授权")
    if status not in ("started", "completed", "blocked", "failed", "interrupted"):
        raise ValueError("未知的桌面 Codex 阶段状态")
    require_pilot_submission_owner(decision.task_id)
    manager = parse_pilot_developer_plan(manager_report) if manager_report is not None else None
    reserve_direct_route(decision, status=status, manager=manager, handoff=handoff)
    configure_llm_logging(capture_development_snapshot().development.logging)
    log_pilot_stage(f"pilot.codex.{status}", request_id=decision.task_id)


def _validate_pilot_call(text: str) -> DevelopmentSnapshot:
    if not isinstance(text, str) or not 1 <= len(text) <= 16_384 or not text.strip():
        raise ValueError("Pilot 输入须为 1 至 16384 字符的非空文本")
    require_pilot_host()
    if get_debug() or get_verbose():
        raise RuntimeError("Pilot 调用前须关闭 LangChain 调试输出")

    snapshot = capture_development_snapshot()
    if not snapshot.development.enabled:
        raise RuntimeError("工作台开发调用未启用")
    return snapshot


def _invoke_pilot(
    text: str,
    *,
    task_id: str,
    planning_request_id: str | None = None,
    manager: PilotManagerReport | None = None,
    manager_outcome: _ManagerOutcome | None = None,
    allowed_actions: frozenset[str] | None = None,
    repair: PilotRepairReview | None = None,
    snapshot: DevelopmentSnapshot | None = None,
) -> PilotDecision:
    if snapshot is None:
        snapshot = _validate_pilot_call(text)
    try:
        task_id = _PILOT_TASK_ID.validate_python(task_id)
    except ValidationError:
        raise ValueError("Pilot 任务编号无效") from None
    settings = snapshot.development
    configure_llm_logging(settings.logging)
    started = perf_counter()
    is_review = allowed_actions is not None and repair is None
    stage = "pilot.review" if is_review else "pilot.plan"
    with (
        use_development_snapshot(snapshot),
        request_context(planning_request_id) as request_id,
        tracing_context(enabled=False),
        use_gemma_material(False),
    ):
        if repair is not None:
            log_event("request.resumed", "Pilot 返修复核", authorized=False, role=Role.PILOT)
            log_pilot_stage("pilot.repair.reviewing")
        elif is_review:
            log_event("request.resumed", "Pilot 规划复核", authorized=False, role=Role.PILOT)
            manager_status = manager.status if manager else manager_outcome or "unconfirmed"
            log_pilot_stage(f"pilot.manager.{manager_status}")
            log_pilot_stage("pilot.review.started")
        else:
            log_event("request.started", "Pilot 规划请求开始", authorized=False, role=Role.PILOT)
            if planning_request_id is not None:
                log_pilot_stage("pilot.plan.requested")
        status = "error"
        stage_result: Literal["failed", "interrupted", "unconfirmed"] = "failed"
        try:
            if not is_request_tracked(request_id):
                raise MonitoringInterruptedError("无法记录本次 Pilot 调用")
            frozen = get_task_agent_settings(planning_request_id) if planning_request_id else None
            role_settings = frozen.for_role("pilot") if frozen is not None else None
            pilot_configuration = (
                PilotConfiguration(frozen.revision, role_settings.effort, role_settings.model)
                if frozen is not None and role_settings is not None
                else None
            )
            with (
                agent_session(
                    "codex",
                    request_id,
                    (),
                    settings,
                    None,
                    pilot_configuration=pilot_configuration,
                ),
                agent_call_context(request_id, Role.PILOT),
            ):
                pilot = get_agent(Role.PILOT, _get_service().model)
                material: dict[str, object] = {"task_id": task_id}
                if is_review:
                    material["manager_review"] = (
                        manager.model_dump(mode="json")
                        if manager
                        else {"status": manager_outcome or "unavailable"}
                    )
                if repair is not None:
                    repair_material: dict[str, object] = {
                        "round": repair.round_number,
                        "failed_check_ids": repair.failed_check_ids,
                        "verified_defect": repair.diagnosis,
                    }
                    if repair.audit_run is not None:
                        repair_material["audit_call_id"] = repair.audit_run.call_id
                    if repair.mixed:
                        repair_material.update(repair.mixed.obligations())
                    material["repair_review"] = repair_material
                reply = invoke_role(
                    pilot,
                    text=text,
                    history=(),
                    material=material,
                    context=ProjectContext(workbench=True),
                    request_id=request_id,
                    phase=None,
                    execution_role=None,
                )
            if not is_request_tracked(request_id):
                raise MonitoringInterruptedError("无法核实本次 Pilot 调用记录")
            if not reply.strip():
                raise UnconfirmedResultError("Pilot 未返回决策回执")
            try:
                decision = parse_role_output(PilotDecision, reply)
            except ValidationError:
                raise ValueError("Pilot 决策回执格式无效") from None
            if decision.task_id != task_id:
                raise ValueError("Pilot 决策回执的任务编号不一致")
            if allowed_actions is not None and decision.action not in allowed_actions:
                raise ValueError("Pilot 的复核动作与当前阶段不符")
            if planning_request_id is not None:
                if repair is None:
                    _log_pilot_decision(decision, is_review=is_review)
                if not is_request_tracked(request_id):
                    raise MonitoringInterruptedError("无法核实本次 Pilot 决策记录")
            status = "completed"
            return decision
        except (MonitoringInterruptedError, TaskCancelledError, CancelledError, KeyboardInterrupt):
            stage_result = "interrupted"
            raise
        except (UnconfirmedResultError, TimeoutExpired):
            stage_result = "unconfirmed"
            raise
        finally:
            if planning_request_id is not None and repair is None and status != "completed":
                log_pilot_stage(f"{stage}.{stage_result}")
            log_event(
                "request.finished",
                "Pilot 独测失败复核结束" if repair is not None else "Pilot 规划请求结束",
                status=status,
                elapsed_ms=round((perf_counter() - started) * 1000, 2),
            )


def _log_pilot_decision(decision: PilotDecision, *, is_review: bool) -> None:
    if is_review:
        match decision.action:
            case "finish":
                log_pilot_stage("pilot.review.completed")
            case "clarify":
                log_pilot_stage("pilot.review.clarify")
            case "stop":
                log_pilot_stage("pilot.review.stopped")
    elif decision.action == "plan":
        log_pilot_stage("pilot.plan.dispatched")
    elif decision.action == "clarify":
        log_pilot_stage("pilot.plan.clarify")
    else:
        log_pilot_stage("pilot.plan.blocked")


def run_development(
    text: str | ChatRequest,
    *,
    execute: bool = False,
    verify_frontend: bool = False,
    agent: AgentProvider | None = None,
    test_targets: tuple[str, ...] = (),
    project_manager_first: bool = False,
    simple_chat: bool = False,
) -> RouteResult:
    """兼容已退役的调用，返回不可用状态。"""
    return RouteResult(status="unavailable", message=LEGACY_WORKFLOW_RETIRED)


def _run_development(
    text: str | ChatRequest,
    *,
    execute: bool,
    verify_frontend: bool = False,
    session: TaskSession | None = None,
    agent: AgentProvider | None = None,
    test_targets: tuple[str, ...] = (),
    snapshot: DevelopmentSnapshot | None = None,
    project_manager_first: bool = False,
    simple_chat: bool = False,
) -> RouteResult:
    """兼容旧评测调用，返回不可用状态。"""
    return RouteResult(status="unavailable", message=LEGACY_WORKFLOW_RETIRED)


def resume_development(
    request_id: str,
    *,
    expected_revision: int,
    clarification: str | None = None,
    execute: bool = False,
) -> RouteResult:
    """兼容旧续跑调用，返回不可用状态。"""
    return RouteResult(status="unavailable", message=LEGACY_WORKFLOW_RETIRED)


def decide_development_task(
    task: DevelopmentTask, decision: TaskDecision
) -> tuple[DevelopmentTask, Callable[[], RouteResult] | None]:
    """旧任务只保留历史读取。"""
    raise DecisionDeniedError(LEGACY_WORKFLOW_RETIRED)
