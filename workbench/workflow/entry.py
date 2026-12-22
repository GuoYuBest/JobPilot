"""本机开发入口。当前需求和指代上文与宿主的单次授权分开传递。"""

import hashlib
import logging
import os
import sqlite3
from collections.abc import Callable
from contextlib import nullcontext
from contextvars import Context
from functools import cache, partial
from pathlib import Path
from threading import Lock
from time import perf_counter

from langchain_core.globals import get_debug, get_verbose
from langsmith import tracing_context

from backend.config import DevelopmentSettings, get_development_settings
from workbench.agents import ROLE_REGISTRY, Role
from workbench.capture.session import CaptureSession, capture_request
from workbench.context.context_session import (
    ContextPersistenceError,
    load_chat_history,
    save_chat_reply,
)
from workbench.context.context_store import ContextStore
from workbench.context.project_context import ProjectContext
from workbench.evaluation.gp_scope import bind_gp_request, gp_root
from workbench.logger import (
    configure_llm_logging,
    is_current_request,
    is_request_tracked,
    log_event,
    request_context,
)
from workbench.logger.event_labels import summarize_request
from workbench.logger.retrieval_metrics import measure_retrieval
from workbench.models.agent_runtime import AgentModel, AgentProvider, agent_session
from workbench.models.codex_workspace import (
    CHILD_MARKER,
    current_evaluation,
    evaluation_root,
    in_evaluation,
)
from workbench.models.material_selection import use_gemma_material
from workbench.monitor import get_monitor_url
from workbench.retrieval.project_ranking import retrieval_session
from workbench.tools.check_tools import is_test_target
from workbench.tools.tool_cache import tool_session
from workbench.workflow.intent import RouteResult, get_router
from workbench.workflow.intent.task_state import (
    ReceiptTrackingError,
    TaskCancelledError,
    TaskPersistenceError,
)

from .chat_request import ChatRequest
from .request_summaries import save_request_summary
from .task_decisions import (
    DecisionDeniedError,
    TaskDecision,
    apply_task_decision,
    check_resume_config,
    validate_linked_repair,
)
from .task_store import (
    DevelopmentTask,
    TaskConflictError,
    TaskSession,
    get_development_task,
    list_development_task_ids,
    open_task_store,
    read_task_snapshot,
)

__all__ = [
    "ChatRequest",
    "DevelopmentTask",
    "TaskDecision",
    "decide_development_task",
    "get_development_task",
    "list_development_task_ids",
    "resume_development",
    "run_development",
]

_lock = Lock()


class _DevelopmentService:
    def __init__(self, settings: DevelopmentSettings) -> None:
        # 执行可能有副作用，不能使用进程中其他模块配置的全局推理缓存。
        self.router = get_router(AgentModel(settings=settings, cache=False))
        self.models = {
            role: AgentModel(settings=settings, role=role, cache=False) for role in ROLE_REGISTRY
        }


_service: _DevelopmentService | None = None


def _get_service(settings: DevelopmentSettings) -> _DevelopmentService:
    global _service
    with _lock:
        if _service is None:
            _service = _DevelopmentService(settings)
        return _service


@cache
def development_build_id() -> str | None:
    """只标识宿主开发代码和角色提示词，不读取凭据、项目资料或用户配置。"""
    root = Path(__file__).resolve().parents[1]
    digest = hashlib.sha256()
    try:
        for folder in (
            "capture",
            "workflow",
            "workflow/intent",
            "agents",
            "agents/prompts",
            "models",
            "tools",
            "context",
            "config",
            "retrieval",
            "logger",
        ):
            sources = sorted(
                p for p in (root / folder).iterdir() if p.suffix in {".py", ".ts", ".sql"}
            )
            if not sources:
                return None
            for path in sources:
                if path.is_symlink() or not path.resolve().is_relative_to(root):
                    return None
                digest.update(path.relative_to(root).as_posix().encode())
                digest.update(hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).digest())
    except OSError:
        return None
    return digest.hexdigest()[:16]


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
        log_event(
            "request.started",
            "开发请求开始",
            authorized=execute is True,
            entry="chat" if chat else "manual",
            build_id=development_build_id(),
            request_summary=summarize_request(current_text, previous_request=previous_request),
        )
    if CHILD_MARKER in os.environ or not settings.enabled:
        log_event("request.blocked", "开发入口未启用或拒绝递归调用", level=logging.WARNING)
        return RouteResult(status="unavailable", message="开发调用已关闭或禁止递归调用。")
    is_local = agent == "gemma"
    is_gp = gp_root(request_id, agent) is not None
    if is_gp and not (
        settings.standard_tools and settings.allow_writes and session and not session.task.revision
    ):
        return RouteResult(status="unavailable", message="GP 需要新评测副本、标准工具及执行授权。")
    if is_local and (chat or (in_evaluation() and not is_gp) or not settings.standard_tools):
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
    service = _get_service(settings)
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
    backend_settings = service.models[Role.BACKEND_DEVELOPER].settings
    if capture and not is_gp and not is_local and is_request_tracked(request_id):
        capture.begin(
            resume=bool(session and session.task.revision),
            chat=chat is not None,
            build=development_build_id(),
            task=current_text,
        )
    retrieval = settings.project_retrieval if is_request_tracked(request_id) else "rules"
    root = evaluation_root()
    evaluation = current_evaluation()
    execution_roles = None
    if is_gp:
        execution_roles = frozenset({Role.BACKEND_DEVELOPER, Role.TEST_ENGINEER})
    elif is_local:
        execution_roles = frozenset({Role.TEST_ENGINEER})
    with (
        open_task_store() if session and can_execute else nullcontext(),
        tool_session() if settings.standard_tools else nullcontext(),
        retrieval_session(
            current_text, "static" if is_local or is_gp else retrieval, settings.gemma_stages
        ),
        use_gemma_material(
            settings.standard_tools
            and retrieval == "gemma_code"
            and not (is_local or is_gp)
            and (evaluation is None or evaluation.runtime_policy),
            settings.gemma_stages,
        ),
        measure_retrieval()
        if retrieval == "gemma_code"
        and settings.gemma_stages.has_retrieval
        and not (is_local or is_gp or in_evaluation())
        else nullcontext(),
    ):
        return service.router.route(
            current_text,
            history=messages,
            context=ProjectContext(root=root, workbench=True)
            if root
            else ProjectContext(workbench=True),
            role_models=service.models,
            allow_execution=can_execute,
            verify_frontend=verify_frontend,
            managed_preflight=(
                not is_local
                and settings.standard_tools
                and backend_settings.standard_tools
                and backend_settings.allow_writes
            ),
            execution_roles=execution_roles,
            plan_execution=chat is not None or is_manual_resume or in_evaluation(),
            prepare_only=prepare_only,
            recorder=session,
        )


def run_development(
    text: str | ChatRequest,
    *,
    execute: bool = False,
    verify_frontend: bool = False,
    agent: AgentProvider | None = None,
    test_targets: tuple[str, ...] = (),
) -> RouteResult:
    """仅供本机开发。对话中的执行任务通过本轮授权检查后自动编排。"""
    return _run_development(
        text,
        execute=execute,
        verify_frontend=verify_frontend,
        agent=agent,
        test_targets=test_targets,
    )


def decide_development_task(
    task: DevelopmentTask, decision: TaskDecision
) -> tuple[DevelopmentTask, Callable[[], RouteResult] | None]:
    """可信监测宿主提交当前版本的操作。只有确认成功才返回本次后台继续调用。"""
    session = apply_task_decision(task, decision)
    if decision.action != "confirm":
        return session.task, None
    return session.task, partial(
        _run_development,
        task.request,
        execute=decision.authorize_execution is True,
        session=session,
    )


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
    elif result.status == "routed" and result.intent == "execution":
        session.save(status="completed")
    else:
        session.save(status="blocked")


def _report_context_failure() -> str:
    log_event("request.failed", "开发会话读写失败", level=logging.ERROR, exc_info=True)
    return "会话上下文读写失败。请核查原文、工作区和已存回执，勿自动重试。"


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
) -> RouteResult:
    started = perf_counter()
    try:
        settings = get_development_settings()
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
        # 已保存的普通任务和 SWE 固定使用 Codex。GP 评测显式指定本轮后端。
        agent = "codex" if session or in_evaluation() else settings.agent_provider
    request = partial(
        _run_request,
        text,
        started=started,
        settings=settings,
        execute=execute,
        verify_frontend=verify_frontend,
        session=session,
        agent=agent,
        test_targets=test_targets,
    )
    if agent == "gemma" and isinstance(text, str) and not in_evaluation():
        # 仅一次性本机请求脱离宿主的 LangChain 跟踪器。评测必须保留原上下文。
        return Context().run(request)
    return request()


def _run_request(
    text: str | ChatRequest,
    *,
    started: float,
    settings: DevelopmentSettings,
    execute: bool,
    verify_frontend: bool,
    session: TaskSession | None,
    agent: AgentProvider,
    test_targets: tuple[str, ...],
) -> RouteResult:
    original_id = session.request_id if session else None
    with (
        request_context(original_id) as request_id,
        tracing_context(enabled=False),
        capture_request(
            settings.capture,
            request_id,
            resume=session is not None,
            excluded=agent != "codex"
            or in_evaluation()
            or bool(session and session.task.is_evaluation),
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
            is_gp = bind_gp_request(text, request_id, agent, execute=execute)
            if agent not in ("gemma", "codex"):
                result = RouteResult(status="unavailable", message="不支持的 Agent。")
            elif verify_frontend is not False and not (
                verify_frontend is True
                and execute is True
                and agent == "codex"
                and settings.standard_tools
                and settings.allow_writes
                and session is None
                and not in_evaluation()
                and not is_gp
                and not test_targets
            ):
                result = RouteResult(
                    status="unavailable",
                    message="前端全量验证仅限已授权执行且使用标准工具的新 Codex 开发请求。",
                )
            elif (
                type(test_targets) is not tuple
                or bool(test_targets) != (agent == "gemma" and execute is True and not is_gp)
                or len(test_targets) > 8
                or any(type(item) is not str or not is_test_target(item) for item in test_targets)
                or len(set(test_targets)) != len(test_targets)
            ):
                result = RouteResult(
                    status="unavailable",
                    message="Gemma 测试需 1 至 8 个不同的 --test-target。",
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
                    and (agent == "codex" or is_gp)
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
                with agent_session(agent, request_id, test_targets):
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
                if session and session.state.status == "completed":
                    try:
                        session.save(status="unconfirmed", stop_reason="monitor_interrupted")
                    except TaskPersistenceError:
                        log_event(
                            "request.failed",
                            "监测中断后任务状态保存失败",
                            level=logging.ERROR,
                            exc_info=True,
                        )
                        warning += "无法确认任务库状态。"
            message = f"{warning}\n{message}"
        elif store and has_execution_reply and status == "routed":
            # 结束事件确认前只保留任务回执，避免并发会话提前读到待核实的执行答复。
            try:
                save_chat_reply(store, request_id, result.message)
            except ContextPersistenceError:
                status = "error"
                message = f"{_report_context_failure()}\n{message}"
                # 监测台取最后一条结束状态。仅更正结果，不重试答复写入或执行。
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
