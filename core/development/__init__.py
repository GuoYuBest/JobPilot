"""本机开发入口。当前需求和指代上文与宿主的单次授权分开传递。"""

import logging
import os
from threading import Lock
from time import perf_counter

from langsmith import tracing_context

from backend.config import DevelopmentSettings, get_development_settings
from core.intent import RouteResult, get_router
from core.logger import configure_llm_logging, log_event, request_context
from core.logger.event_labels import summarize_request
from core.roles import ROLE_REGISTRY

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


def run_development(text: str | ChatRequest, *, execute: bool = False) -> RouteResult:
    """仅供本机开发调用。execute 必须由可信宿主根据本轮明确要求提供。"""
    chat = text if isinstance(text, ChatRequest) else None
    current_text = text if isinstance(text, str) else text.text
    with request_context() as request_id, tracing_context(enabled=False):
        started = perf_counter()
        try:
            settings = get_development_settings()
        except (OSError, ValueError):
            log_event("config.failed", "开发配置加载失败", level=logging.CRITICAL, exc_info=True)
            raise
        configure_llm_logging(settings.logging)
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
        result: RouteResult | None = None
        try:
            if CHILD_MARKER in os.environ or not settings.enabled:
                log_event("request.blocked", "开发入口未启用或拒绝递归调用", level=logging.WARNING)
                result = RouteResult(status="unavailable", message="开发调用已关闭或禁止递归调用。")
            elif chat and not settings.auto_route:
                log_event("request.blocked", "对话自动分派已关闭", level=logging.WARNING)
                result = RouteResult(status="unavailable", message="本项目已关闭对话自动分派。")
            else:
                service = _get_service(settings)
                result = service.router.route(
                    current_text,
                    history=chat.get_history() if chat else (),
                    role_models=service.models,
                    allow_execution=execute is True and settings.allow_writes,
                )
            return result.model_copy(update={"request_id": request_id})
        finally:
            log_event(
                "request.finished",
                "开发请求结束",
                status=result.status if result else "error",
                intent=result.intent if result else None,
                elapsed_ms=round((perf_counter() - started) * 1000, 2),
            )
