"""本机开发入口。当前需求和指代上文与宿主的单次授权分开传递。"""

import logging
import os
import re
import sqlite3
from collections.abc import Callable
from contextlib import nullcontext
from functools import partial
from threading import Lock
from time import perf_counter

from langchain_core.globals import get_debug, get_verbose
from langsmith import tracing_context
from pydantic import TypeAdapter, ValidationError

from backend.config import (
    DevelopmentSettings,
    DevelopmentSnapshot,
    capture_development_snapshot,
    get_development_settings,
    use_development_snapshot,
)
from workbench.agents import ROLE_REGISTRY, Role
from workbench.agents.pilot import PilotDecision, PilotTaskId
from workbench.agents.pilot_manager import PilotManagerReport
from workbench.agents.role_agents import get_agent, invoke_role
from workbench.capture.session import CaptureSession, capture_request
from workbench.context.context_session import (
    ContextPersistenceError,
    load_chat_history,
    save_chat_reply,
)
from workbench.context.context_store import ContextStore
from workbench.context.project_context import ProjectContext
from workbench.logger import (
    agent_call_context,
    configure_llm_logging,
    is_current_request,
    is_request_tracked,
    log_event,
    request_context,
)
from workbench.logger.retrieval_metrics import measure_retrieval
from workbench.models.agent_runtime import (
    AgentModel,
    AgentProvider,
    EvaluationPolicy,
    agent_session,
    bind_evaluation_request,
)
from workbench.models.codex_workspace import (
    CHILD_MARKER,
    current_evaluation,
    evaluation_root,
    in_evaluation,
)
from workbench.models.material_selection import use_gemma_material
from workbench.monitor import get_monitor_url
from workbench.retrieval.project_ranking import retrieval_session
from workbench.tools.tool_cache import tool_session
from workbench.workflow.intent import RouteResult, get_router
from workbench.workflow.intent.output_schema import parse_role_output
from workbench.workflow.intent.task_state import (
    MonitoringInterruptedError,
    ReceiptTrackingError,
    StopReason,
    TaskCancelledError,
    TaskPersistenceError,
    UnconfirmedResultError,
    WorkspaceBusyError,
)

from .chat_request import ChatRequest
from .request_logging import development_build_id as development_build_id
from .request_logging import log_request_start
from .request_summaries import save_request_summary
from .task_decisions import (
    DecisionDeniedError,
    TaskDecision,
    apply_task_decision,
    check_execution_handoff,
    check_resume_config,
    is_initial_linked_planning,
    validate_linked_repair,
)
from .task_store import (
    DevelopmentTask,
    TaskConflictError,
    TaskSession,
    get_development_task,
    list_development_task_ids,
    lock_task_store,
    open_task_store,
    read_task_snapshot,
)
from .workspace_write import workspace_write

__all__ = [
    "begin_pilot_planning",
    "ChatRequest",
    "DevelopmentTask",
    "TaskDecision",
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


class _DevelopmentService:
    def __init__(self) -> None:
        # 执行可能有副作用，不能使用进程中其他模块配置的全局推理缓存。
        self.router = get_router(AgentModel(cache=False))
        self.models = {role: AgentModel(role=role, cache=False) for role in ROLE_REGISTRY}


_service: _DevelopmentService | None = None


def _get_service() -> _DevelopmentService:
    global _service
    with _lock:
        if _service is None:
            _service = _DevelopmentService()
        return _service


def _dispatch_request(
    text: str | ChatRequest,
    request_id: str,
    *,
    execute: bool,
    session: TaskSession | None,
    settings: DevelopmentSettings,
    store: ContextStore | None,
    agent: AgentProvider = "codex",
    capture: CaptureSession | None = None,
    verify_frontend: bool = False,
    trial: EvaluationPolicy | None = None,
    project_manager_first: bool = False,
    simple_chat: bool = False,
) -> RouteResult:
    is_manual_resume = bool(session and session.task.revision and session.task.source == "manual")
    chat = text if isinstance(text, ChatRequest) and not is_manual_resume else None
    current_text = text if isinstance(text, str) else text.text
    history = chat.history if chat else ()
    previous_request = next(
        (message.content for message in reversed(history) if message.role == "user"), ""
    )
    if session and session.task.revision:
        log_event("request.resumed", "开发任务继续", authorized=execute is True)
    else:
        log_request_start(
            current_text,
            execute=execute,
            entry="chat" if chat else "manual",
            previous_request=previous_request,
        )
    if CHILD_MARKER in os.environ or not settings.enabled:
        log_event("request.blocked", "开发入口未启用或拒绝递归调用", level=logging.WARNING)
        return RouteResult(status="unavailable", message="开发调用已关闭或禁止递归调用。")
    is_local = agent == "gemma"
    if simple_chat and (
        chat is None
        or not project_manager_first
        or session is None
        or session.task.revision
        or trial is not None
        or in_evaluation()
        or is_local
    ):
        return RouteResult(status="unavailable", message="最小线路仅接受新建的日常 Codex 对话。")
    if trial is not None and not (
        settings.standard_tools and settings.allow_writes and session and not session.task.revision
    ):
        return RouteResult(status="unavailable", message="评测执行需要新副本、标准工具及执行授权。")
    if is_local and (chat or (in_evaluation() and trial is None) or not settings.standard_tools):
        return RouteResult(
            status="unavailable", message="本机 Gemma 仅支持启用标准工具的手动入口。"
        )
    if is_local and (get_debug() or get_verbose()):
        return RouteResult(
            status="unavailable", message="请关闭 LangChain 调试输出后使用本机 Gemma。"
        )
    if is_local and not is_request_tracked(request_id):
        return RouteResult(status="unavailable", message="本机 Gemma 需启用开发监测，未调用模型。")
    if chat and not settings.auto_route:
        log_event("request.blocked", "对话自动分派已关闭", level=logging.WARNING)
        return RouteResult(status="unavailable", message="本项目已关闭对话自动分派。")
    if session and session.task.is_evaluation != in_evaluation():
        return RouteResult(status="unavailable", message="评测任务只能在独立副本中运行。")
    prepare_only = bool(session and session.task.revision and execute is False)
    if (execute is True or prepare_only) and not is_request_tracked(request_id):
        log_event("request.tracking.failed", "执行请求开始事件未写入", level=logging.ERROR)
        return RouteResult(
            status="unavailable",
            message="无法记录本次执行，未调用模型。请检查开发日志目录和 INFO 等级。",
        )
    if session and session.task.repair_origin:
        try:
            validate_linked_repair(session.task)
        except (OSError, sqlite3.Error, ValueError, RuntimeError, LookupError, TypeError):
            message = "关联修复的原任务或案例无法再次核实，未启动角色。"
            log_event("request.repair.blocked", message, level=logging.WARNING)
            return RouteResult(status="unavailable", message=message)
    service = _get_service()
    if chat and store:
        messages = load_chat_history(
            store, chat, request_id, is_resume=bool(session and session.task.revision)
        )
    else:
        messages = chat.get_history() if chat else []
    if session:
        messages.extend(item.to_message() for item in session.task.clarifications)
        if not current_text.strip() and session.task.clarifications:
            current_text = messages.pop().text
    can_execute = execute is True and settings.allow_writes
    if capture and trial is None and not is_local and is_request_tracked(request_id):
        capture.begin(
            resume=bool(
                session and session.task.revision and not is_initial_linked_planning(session.task)
            ),
            chat=chat is not None,
            build=development_build_id(),
            task=current_text,
        )
    retrieval = (
        "static"
        if simple_chat
        else settings.project_retrieval
        if is_request_tracked(request_id)
        else "rules"
    )
    root = evaluation_root()
    evaluation = current_evaluation()
    context = ProjectContext(root=root, workbench=True) if root else ProjectContext(workbench=True)
    execution_roles = None
    if trial is not None:
        execution_roles = trial.roles
    elif is_local:
        execution_roles = frozenset({Role.TEST_ENGINEER})
    with (
        open_task_store() if session and can_execute else nullcontext(),
        tool_session() if settings.standard_tools else nullcontext(),
        retrieval_session(
            current_text,
            "static" if is_local or trial is not None else retrieval,
            settings.gemma_stages,
        ),
        use_gemma_material(
            settings.standard_tools
            and retrieval == "gemma_code"
            and not (is_local or trial is not None)
            and (evaluation is None or evaluation.runtime_policy),
            settings.gemma_stages,
        ),
        measure_retrieval()
        if retrieval == "gemma_code"
        and settings.gemma_stages.has_retrieval
        and not (is_local or in_evaluation())
        else nullcontext(),
    ):
        return service.router.route(
            current_text,
            history=messages,
            context=context,
            role_models=service.models,
            allow_execution=can_execute,
            verify_frontend=verify_frontend,
            managed_preflight=(not is_local and settings.standard_tools and settings.allow_writes),
            execution_roles=execution_roles,
            plan_execution=chat is not None or is_manual_resume or in_evaluation(),
            prepare_only=prepare_only,
            project_manager_mode=("discussion" if execute is False else "classify")
            if project_manager_first
            else None,
            simple_chat=simple_chat,
            recorder=session,
            host_planning=chat.host_planning if chat else None,
            execution_guard=partial(workspace_write, context.root, request_id)
            if can_execute
            else None,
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
    """仅供本机开发。最小线路只用于新建的日常 Codex JSON 对话。"""
    return _run_development(
        text,
        execute=execute,
        verify_frontend=verify_frontend,
        agent=agent,
        test_targets=test_targets,
        project_manager_first=project_manager_first,
        simple_chat=simple_chat,
    )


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
                pilot = get_agent(Role.PILOT, _get_service().models[Role.PILOT])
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
            _log_request_end(None, status, started)


def decide_development_task(
    task: DevelopmentTask, decision: TaskDecision
) -> tuple[DevelopmentTask, Callable[[], RouteResult] | None]:
    """可信监测宿主提交当前版本的操作。只有确认成功才返回本次后台继续调用。"""
    session = apply_task_decision(task, decision)
    if decision.action != "confirm":
        return session.task, None
    return session.task, partial(_run_confirmed, session.request_id, session.task.revision)


def _run_confirmed(request_id: str, accepted_revision: int) -> RouteResult:
    """后台续接通过原任务版本领取，闭包只携带编号和接受版本。"""
    session = None
    try:
        task = read_task_snapshot(request_id)
        if task is None or task.revision != accepted_revision or task.state.status != "ready":
            raise TaskConflictError("确认已领取、取消或过期")
        session = TaskSession(task)
        snapshot = capture_development_snapshot()
        try:
            execute = check_execution_handoff(task, snapshot.development)
        except (TaskConflictError, DecisionDeniedError):
            session.save(status="blocked")
            raise
        session.claim_execution(accepted_revision)
    except (
        TaskConflictError,
        TaskPersistenceError,
        DecisionDeniedError,
        ValueError,
        OSError,
        sqlite3.Error,
    ):
        if session is not None and session.task.repair_origin is not None:
            with request_context(request_id):
                log_event(
                    "request.repair.blocked", "关联修复的原任务或案例无法再次核实，未启动角色。"
                )
        return RouteResult(
            status="unavailable",
            message="原确认已领取、取消或无法核实，未启动角色。",
            request_id=request_id,
            monitor_url=get_monitor_url(request_id),
        )
    return _run_development(task.request, execute=execute, session=session, snapshot=snapshot)


def resume_development(
    request_id: str,
    *,
    expected_revision: int,
    clarification: str | None = None,
    execute: bool = False,
) -> RouteResult:
    """仅可信宿主可显式恢复原版本。编号、补充说明与之前的授权均不能授予写权限。"""
    if execute is not True or CHILD_MARKER in os.environ:
        return RouteResult(status="unavailable", message="恢复开发任务需要宿主本次明确授权。")
    try:
        task = read_task_snapshot(request_id)
        if task is None or task.is_evaluation:
            return RouteResult(status="unavailable", message="开发任务不存在。")
        if (
            task.state.status == "ready"
            and task.execution_handoff is not None
            and not task.execution_handoff.deferred
        ):
            raise TaskConflictError("该版本已有执行接手凭据")
        if task.source == "manual":
            if clarification is not None:
                raise DecisionDeniedError("手动任务执行确认不能同时补充说明。")
            if type(expected_revision) is not int or task.revision != expected_revision:
                raise TaskConflictError("任务版本已变化")
            session = apply_task_decision(
                task,
                TaskDecision(
                    action="confirm", expected_revision=expected_revision, authorize_execution=True
                ),
            )
            return _run_confirmed(session.request_id, session.task.revision)
        else:
            check_resume_config(task, get_development_settings(), execute=True)
            session = TaskSession(task)
            session.claim(expected_revision, clarification)
    except DecisionDeniedError as error:
        return RouteResult(status="unavailable", message=str(error))
    except TaskConflictError:
        return RouteResult(
            status="unavailable", message="版本、答复或暂停位置不匹配，请核对原任务，勿自动重试。"
        )
    except (ValueError, OSError, sqlite3.Error):
        return RouteResult(status="error", message="无法核实开发任务或恢复条件，未启动角色。")
    return _run_development(task.request, execute=execute, session=session)


def _record_result(session: TaskSession, result: RouteResult) -> None:
    """先确认停止位置，避免最终状态保存失败时仍发布成功事件。"""
    if result.status == "clarify":
        if session.state.status != "waiting_confirmation":
            session.save(status="waiting_confirmation", question=result.message)
        return
    if not session.task.revision or session.state.status in ("blocked", "failed"):
        return
    if not is_request_tracked(session.request_id):
        if session.state.stop_reason != "monitor_interrupted":
            session.save(status="unconfirmed", question=None, stop_reason="monitor_interrupted")
    elif result.status == "error":
        if session.state.status != "unconfirmed" or not session.state.stop_reason:
            session.save(status="unconfirmed", question=None, stop_reason="unknown_result")
    elif result.status != "routed" or result.intent != "execution":
        session.save(status="blocked")


def _report_context_failure() -> str:
    log_event("request.failed", "开发会话读写失败", level=logging.ERROR, exc_info=True)
    return "会话上下文读写失败。请核查原文、工作区和已存回执，勿自动重试。"


def _mark_completion_failed(session: TaskSession | None, reason: StopReason) -> None:
    if session is None or not session.task.revision:
        return
    try:
        task = read_task_snapshot(session.request_id)
        if task is not None:
            session.task = task
            if task.state.status in ("ready", "unconfirmed"):
                session.save(status="unconfirmed", stop_reason=reason)
    except (TaskPersistenceError, ValueError, OSError, sqlite3.Error):
        log_event("request.failed", "执行收尾后任务状态保存失败", level=logging.ERROR)


class _CompletionTrackingError(RuntimeError):
    """成功结束事件未签收，事务应回滚。"""


def _finish_execution(
    session: TaskSession | None,
    store: ContextStore | None,
    request_id: str,
    result: RouteResult,
    started: float,
) -> None:
    def checkpoint() -> None:
        if session and session.task.revision:
            session.save(status="completed")
        _log_request_end(result, "routed", started)
        if not is_request_tracked(request_id):
            raise _CompletionTrackingError("未确认成功结束事件")

    original = session.task if session is not None else None
    try:
        if store:
            save_chat_reply(store, request_id, result.message, before_commit=checkpoint)
        elif session and session.task.revision:
            with lock_task_store() as db, db:
                db.execute("BEGIN IMMEDIATE")
                checkpoint()
        else:
            checkpoint()
    except Exception:
        if session is not None and original is not None:
            session.task = original
        raise


def _log_request_end(
    result: RouteResult | None, status: str, started: float, *, is_paused: bool = False
) -> None:
    log_event(
        "request.paused" if is_paused else "request.finished",
        "等待用户确认" if is_paused else "开发请求结束",
        status=status,
        intent=result.intent if result else None,
        elapsed_ms=round((perf_counter() - started) * 1000, 2),
    )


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
    started = perf_counter()
    try:
        if snapshot is None:
            snapshot = capture_development_snapshot()
        settings = snapshot.development
        configure_llm_logging(settings.logging)
    except (OSError, ValueError):
        with request_context(session.request_id if session else None) as request_id:
            log_event("config.failed", "开发配置加载失败", level=logging.CRITICAL, exc_info=True)
            _log_request_end(None, "error", started)
            return RouteResult(
                status="error",
                message="本次监测记录可能缺失。\n开发入口初始化失败，请检查配置和日志。",
                request_id=request_id,
                monitor_url=get_monitor_url(request_id),
            )
    if agent is None:
        # 普通任务固定使用 Codex。GP 评测显式指定本轮后端。
        agent = "codex"
    request = partial(
        _run_request,
        text,
        started=started,
        snapshot=snapshot,
        execute=execute,
        verify_frontend=verify_frontend,
        session=session,
        agent=agent,
        test_targets=test_targets,
        project_manager_first=project_manager_first,
        simple_chat=simple_chat,
    )
    return request()


def _run_request(
    text: str | ChatRequest,
    *,
    started: float,
    snapshot: DevelopmentSnapshot,
    execute: bool,
    verify_frontend: bool,
    session: TaskSession | None,
    agent: AgentProvider,
    test_targets: tuple[str, ...],
    project_manager_first: bool = False,
    simple_chat: bool = False,
) -> RouteResult:
    original_id = session.request_id if session else None
    settings = snapshot.development
    desktop_chat = (
        (project_manager_first is True or simple_chat is True)
        and isinstance(text, ChatRequest)
        and session is None
        and not in_evaluation()
    )
    with (
        use_development_snapshot(snapshot),
        request_context(original_id) as request_id,
        tracing_context(enabled=False),
        capture_request(
            settings.capture,
            request_id,
            resume=session is not None,
            excluded=agent != "codex"
            or in_evaluation()
            or bool(session and session.task.is_evaluation)
            or (desktop_chat and execute is False),
        ) as capture,
    ):
        start = len(session.state.dispatch_runs) if capture and session else 0
        if not is_current_request(request_id):
            log_event(
                "request.tracking.failed", "开发请求编号无效，已停止分派", level=logging.ERROR
            )
            return RouteResult(status="unavailable", message="未取得有效的 JobPilot 请求编号。")
        result: RouteResult | None = None
        store: ContextStore | None = None
        try:
            trial = bind_evaluation_request(text, request_id, agent, execute)
            if agent not in ("gemma", "codex"):
                result = RouteResult(status="unavailable", message="不支持的 Agent。")
            elif agent == "gemma" and trial is None:
                result = RouteResult(
                    status="unavailable", message="工作台使用 Codex，Gemma 用于辅助。"
                )
            elif verify_frontend is not False and not (
                verify_frontend is True
                and execute is True
                and agent == "codex"
                and settings.standard_tools
                and settings.allow_writes
                and session is None
                and not in_evaluation()
                and trial is None
                and not test_targets
            ):
                result = RouteResult(
                    status="unavailable",
                    message="前端全量验证仅限已授权执行且使用标准工具的新 Codex 开发请求。",
                )
            elif type(test_targets) is not tuple or test_targets:
                result = RouteResult(
                    status="unavailable",
                    message="工作台已停用 Gemma 主角色的单次测试入口。",
                )
            else:
                if isinstance(text, ChatRequest) and text.session_id is not None:
                    if settings.context.enabled and text.text.strip():
                        store = ContextStore(session_id=text.session_id)
                    elif session is None:
                        # 关闭时不在任务快照留下会话关联，日后开启也不追溯绑定。
                        text = text.model_copy(update={"session_id": None})
                if (
                    session is None
                    and (agent == "codex" or trial is not None)
                    and (isinstance(text, ChatRequest) or execute is True)
                ):
                    request = text if isinstance(text, ChatRequest) else ChatRequest(text=text)
                    session = TaskSession(
                        DevelopmentTask(
                            request_id=request_id,
                            request=request,
                            source="chat" if isinstance(text, ChatRequest) else "manual",
                            is_evaluation=in_evaluation(),
                        )
                    )
                with agent_session(agent, request_id, test_targets, settings, trial):
                    result = _dispatch_request(
                        text,
                        request_id,
                        execute=execute,
                        verify_frontend=verify_frontend,
                        session=session,
                        settings=settings,
                        store=store,
                        agent=agent,
                        capture=capture,
                        trial=trial,
                        project_manager_first=desktop_chat,
                        simple_chat=simple_chat,
                    )
                if session:
                    _record_result(session, result)
                if (not session or not session.task.revision) and result.summary.strip():
                    try:
                        save_request_summary(request_id, result.summary)
                    except (OSError, sqlite3.Error, ValueError):
                        log_event(
                            "request.summary.failed", "请求摘要保存失败", level=logging.WARNING
                        )
                if store and result.status == "routed" and result.intent != "execution":
                    save_chat_reply(store, request_id, result.message)
        except WorkspaceBusyError:
            try:
                if session:
                    session.defer_execution()
            except (TaskConflictError, OSError, sqlite3.Error, ValueError):
                log_event("request.failed", "工作区占用状态保存失败", level=logging.ERROR)
            log_event(
                "request.blocked", "工作区已有受管操作，未启动执行角色", level=logging.WARNING
            )
            result = RouteResult(
                status="unavailable",
                intent="execution",
                message="工作区已有受管操作或待核实占用，未启动执行角色。",
            )
        except TaskCancelledError:
            result = RouteResult(
                status="unavailable", message="已取消后续步骤，已执行的操作和回执保留，请核查。"
            )
        except TaskPersistenceError as error:
            if isinstance(error, ReceiptTrackingError):
                log_event("request.failed", "角色答复的摘要使用记录未确认", level=logging.ERROR)
                warning = "答复已返回，摘要使用记录未确认。请核查原任务回执和工作区，勿自动重试。"
            elif isinstance(error, ContextPersistenceError):
                warning = _report_context_failure()
            else:
                log_event(
                    "request.failed", "开发任务状态保存失败", level=logging.ERROR, exc_info=True
                )
                warning = "任务状态待核实。请先核查工作区和已存回执，勿自动重试。"
            if result is None:
                result = RouteResult(status="error", message=warning)
            else:
                result = result.model_copy(
                    update={"status": "error", "message": f"{warning}\n{result.message}"}
                )
        except Exception:
            log_event("request.failed", "开发入口处理失败", level=logging.ERROR, exc_info=True)
            result = RouteResult(
                status="error", message="开发分派失败，结果未确认。请先核查工作区，勿自动重试。"
            )
        finally:
            status = result.status if result else "error"
            has_execution_reply = (
                result is not None and status == "routed" and result.intent == "execution"
            )
            if has_execution_reply and not is_request_tracked(request_id):
                status = "error"
            if not has_execution_reply or status != "routed":
                _log_request_end(
                    result, status, started, is_paused=session is not None and status == "clarify"
                )
        message = result.message
        if execute is True and status == "routed" and not has_execution_reply:
            message = f"本次只获得了只读答复，未执行工作区操作。\n{message}"
        # 结束事件本身也可能写入失败。
        if not is_request_tracked(request_id):
            warning = "本次监测记录可能缺失。"
            if has_execution_reply:
                warning += "执行结果待核实，勿自动重试。"
                status = "error"
                _mark_completion_failed(session, "monitor_interrupted")
            message = f"{warning}\n{message}"
        elif has_execution_reply and status == "routed":
            try:
                _finish_execution(session, store, request_id, result, started)
            except _CompletionTrackingError:
                status = "error"
                message = f"本次监测记录可能缺失。执行结果待核实，勿自动重试。\n{message}"
                _mark_completion_failed(session, "monitor_interrupted")
            except TaskCancelledError:
                status = "unavailable"
                message = "已取消后续步骤，已执行的操作和回执保留，请核查。"
                _mark_completion_failed(session, "unknown_result")
                _log_request_end(result, status, started)
            except ContextPersistenceError:
                status = "error"
                message = f"{_report_context_failure()}\n{message}"
                _mark_completion_failed(session, "unknown_result")
                _log_request_end(result, status, started)
            except (OSError, TaskPersistenceError, sqlite3.Error):
                status = "error"
                message = f"任务完成状态待核实。请核查原任务，勿自动重试。\n{message}"
                _log_request_end(result, status, started)
        if capture:
            capture.finalize(status, session.state if session else None, start)
        return result.model_copy(
            update={
                "status": status,
                "message": message,
                "request_id": request_id,
                "monitor_url": get_monitor_url(request_id),
            }
        )
