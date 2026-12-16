"""本机开发入口。当前需求和指代上文与宿主的单次授权分开传递。"""

import logging
import os
from threading import Lock
from time import perf_counter

from langsmith import tracing_context

from backend.config import DevelopmentSettings, get_development_settings
from core.intent import RouteResult, get_router
from core.logger import (
    configure_llm_logging,
    is_current_request,
    is_request_tracked,
    log_event,
    request_context,
)
from core.logger.event_labels import summarize_request
from core.monitor import get_monitor_url
from core.roles import ROLE_REGISTRY, Role

from .chat_request import ChatRequest
from .codex_model import CHILD_MARKER, CodexChatModel

__all__ = ["ChatRequest", "run_development"]

_lock = Lock()


class _DevelopmentService:
    def __init__(self, settings: DevelopmentSettings) -> None:
        # 执行可能有副作用，不能使用进程中其他模块配置的全局推理缓存。
        self.router = get_router(CodexChatModel(settings=settings, cache=False))
        self.models = {
            role: CodexChatModel(settings=settings, role=role, cache=False)
            for role in ROLE_REGISTRY
        }


_service: _DevelopmentService | None = None


def _get_service(settings: DevelopmentSettings) -> _DevelopmentService:
    global _service
    with _lock:
        if _service is None:
            _service = _DevelopmentService(settings)
        return _service


def _dispatch_request(
    text: str | ChatRequest, request_id: str, *, execute: bool, expected_role: Role | None
) -> RouteResult:
    try:
        settings = get_development_settings()
        configure_llm_logging(settings.logging)
    except (OSError, ValueError):
        log_event("config.failed", "开发配置加载失败", level=logging.CRITICAL, exc_info=True)
        return RouteResult(status="error", message="开发入口初始化失败，请检查配置和日志。")

    chat = text if isinstance(text, ChatRequest) else None
    current_text = text if isinstance(text, str) else text.text
    history = chat.history if chat else ()
    previous_request = next(
        (message.content for message in reversed(history) if message.role == "user"), ""
    )
    log_event(
        "request.started",
        "开发请求开始",
        authorized=execute is True,
        entry="chat" if chat else "manual",
        request_summary=summarize_request(current_text, previous_request=previous_request),
    )
    if CHILD_MARKER in os.environ or not settings.enabled:
        log_event("request.blocked", "开发入口未启用或拒绝递归调用", level=logging.WARNING)
        return RouteResult(status="unavailable", message="开发调用已关闭或禁止递归调用。")
    if chat and not settings.auto_route:
        log_event("request.blocked", "对话自动分派已关闭", level=logging.WARNING)
        return RouteResult(status="unavailable", message="本项目已关闭对话自动分派。")
    if execute is True and not is_request_tracked(request_id):
        log_event("request.tracking.failed", "执行请求开始事件未写入", level=logging.ERROR)
        return RouteResult(
            status="unavailable",
            message="无法记录本次执行，未调用模型。请检查开发日志目录和 INFO 等级。",
        )
    service = _get_service(settings)
    return service.router.route(
        current_text,
        history=chat.get_history() if chat else (),
        role_models=service.models,
        allow_execution=execute is True and settings.allow_writes,
        expected_role=expected_role,
    )


def run_development(
    text: str | ChatRequest, *, execute: bool = False, expected_role: Role | None = None
) -> RouteResult:
    """仅供本机开发。execute 需要本轮明确授权，expected_role 只限制单项分工。"""
    with request_context() as request_id, tracing_context(enabled=False):
        if not is_current_request(request_id):
            log_event(
                "request.tracking.failed", "开发请求编号无效，已停止分派", level=logging.ERROR
            )
            return RouteResult(status="unavailable", message="未取得有效的 JobPilot 请求编号。")
        started = perf_counter()
        result: RouteResult | None = None
        try:
            result = _dispatch_request(
                text, request_id, execute=execute, expected_role=expected_role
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
            requires_tracking = has_execution_reply or (
                expected_role is not None and status == "routed"
            )
            if requires_tracking and not is_request_tracked(request_id):
                status = "error"
            log_event(
                "request.finished",
                "开发请求结束",
                status=status,
                intent=result.intent if result else None,
                elapsed_ms=round((perf_counter() - started) * 1000, 2),
            )
        message = result.message
        if execute is True and status == "routed" and not has_execution_reply:
            message = f"本次只获得了只读答复，未执行工作区操作。\n{message}"
        # 结束事件本身也可能写入失败。
        if not is_request_tracked(request_id):
            warning = "本次监测记录可能缺失。"
            if requires_tracking:
                warning += (
                    "执行结果待核实，勿自动重试。"
                    if has_execution_reply
                    else ("任务结果待核实，已停止调度。")
                )
                status = "error"
            message = f"{warning}\n{message}"
        return result.model_copy(
            update={
                "status": status,
                "message": message,
                "request_id": request_id,
                "monitor_url": get_monitor_url(request_id),
            }
        )
