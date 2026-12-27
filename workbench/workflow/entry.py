"""工作台 Pilot 入口及旧任务的历史读取兼容接口。"""

import os
import re
from collections.abc import Callable
from threading import Lock
from time import perf_counter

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
from workbench.models.agent_runtime import AgentModel, AgentProvider, agent_session
from workbench.models.codex_workspace import CHILD_MARKER, in_evaluation
from workbench.models.material_selection import use_gemma_material
from workbench.workflow.intent import RouteResult
from workbench.workflow.intent.output_schema import parse_role_output
from workbench.workflow.intent.task_state import MonitoringInterruptedError, UnconfirmedResultError

from .chat_request import ChatRequest
from .request_logging import development_build_id as development_build_id
from .task_decisions import DecisionDeniedError, TaskDecision
from .task_store import (
    DevelopmentTask,
    TaskSession,
    get_development_task,
    list_development_task_ids,
)

__all__ = [
    "ChatRequest",
    "DevelopmentTask",
    "TaskDecision",
    "begin_pilot_planning",
    "decide_development_task",
    "get_development_task",
    "list_development_task_ids",
    "resume_development",
    "review_pilot_manager",
    "run_development",
    "run_pilot",
]

_lock = Lock()
_PILOT_TASK_ID = TypeAdapter(PilotTaskId)
_PILOT_PLANNING_ID = re.compile(r"[0-9a-f]{32}")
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
    """显式请求 Pilot 给出只读决策建议，宿主不执行建议中的动作。"""
    return _invoke_pilot(text, task_id=task_id)


def begin_pilot_planning(text: str, *, task_id: str) -> PilotDecision:
    """以宿主新建的 UUID 同时关联原生规划任务和两次 Pilot 调用。"""
    if not isinstance(task_id, str) or not _PILOT_PLANNING_ID.fullmatch(task_id):
        raise ValueError("原生规划需使用宿主新建的 UUID 编号")
    return _invoke_pilot(text, task_id=task_id, planning_request_id=task_id)


def review_pilot_manager(
    text: str, *, dispatch: PilotDecision, report: str | None
) -> PilotDecision:
    """在桌面宿主核对原生子线程后，请 Pilot 评阅同一任务的规划回执。"""
    if (
        not isinstance(dispatch, PilotDecision)
        or dispatch.action != "plan"
        or not _PILOT_PLANNING_ID.fullmatch(dispatch.task_id)
    ):
        raise ValueError("须提供本轮 Pilot 的规划决定")
    if report is None:
        manager = None
    else:
        if not isinstance(report, str) or len(report) > 16_384:
            raise ValueError("项目经理规划回执格式无效")
        try:
            manager = parse_role_output(PilotManagerReport, report)
        except ValidationError:
            raise ValueError("项目经理规划回执格式无效") from None
        if manager.task_id != dispatch.task_id:
            raise ValueError("项目经理规划回执的任务编号不一致")

    allowed = {"stop"}
    if manager is not None:
        if manager.status in ("ready", "clarify"):
            allowed.add("clarify")
        if manager.status == "ready":
            allowed.add("finish")
    return _invoke_pilot(
        text,
        task_id=dispatch.task_id,
        planning_request_id=dispatch.task_id,
        manager_material=manager.model_dump(mode="json") if manager else {"status": "unavailable"},
        allowed_actions=frozenset(allowed),
    )


def _invoke_pilot(
    text: str,
    *,
    task_id: str,
    planning_request_id: str | None = None,
    manager_material: dict[str, object] | None = None,
    allowed_actions: frozenset[str] | None = None,
) -> PilotDecision:
    if not isinstance(text, str) or not 1 <= len(text) <= 16_384 or not text.strip():
        raise ValueError("Pilot 输入须为 1 至 16384 字符的非空文本")
    try:
        task_id = _PILOT_TASK_ID.validate_python(task_id)
    except ValidationError:
        raise ValueError("Pilot 任务编号无效") from None
    if CHILD_MARKER in os.environ or in_evaluation():
        raise RuntimeError("Pilot 仅供日常工作台显式调用")
    if get_debug() or get_verbose():
        raise RuntimeError("Pilot 调用前须关闭 LangChain 调试输出")

    snapshot = capture_development_snapshot()
    settings = snapshot.development
    if not settings.enabled:
        raise RuntimeError("工作台开发调用未启用")
    configure_llm_logging(settings.logging)
    started = perf_counter()
    with (
        use_development_snapshot(snapshot),
        request_context(planning_request_id) as request_id,
        tracing_context(enabled=False),
        use_gemma_material(False),
    ):
        if manager_material is None:
            log_event("request.started", "Pilot 只读请求开始", authorized=False, role=Role.PILOT)
        else:
            log_event("request.resumed", "Pilot 只读规划复核", authorized=False, role=Role.PILOT)
        status = "error"
        try:
            if not is_request_tracked(request_id):
                raise MonitoringInterruptedError("无法记录本次 Pilot 调用")
            with (
                agent_session("codex", request_id, (), settings, None),
                agent_call_context(request_id, Role.PILOT),
            ):
                pilot = get_agent(Role.PILOT, _get_service().model)
                material: dict[str, object] = {"task_id": task_id}
                if manager_material is not None:
                    material["manager_review"] = manager_material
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
                raise ValueError("Pilot 的规划复核动作与当前阶段不符")
            status = "completed"
            return decision
        finally:
            log_event(
                "request.finished",
                "Pilot 只读请求结束",
                status=status,
                elapsed_ms=round((perf_counter() - started) * 1000, 2),
            )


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
