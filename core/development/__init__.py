"""开发者宿主入口。只接受需求原文和本次独立授权，不接受模型、路径或工具参数。"""

import os
from threading import Lock

from langsmith import tracing_context

from backend.config import DevelopmentSettings, get_settings
from backend.logger import get_logger, request_context
from core.intent import RouteResult, get_router
from core.roles import ROLE_REGISTRY

from .codex_model import CHILD_MARKER, CodexChatModel

__all__ = ["run_development"]

_logger = get_logger("development")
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


def run_development(text: str, *, execute: bool = False) -> RouteResult:
    """仅供本机开发调用。execute 必须由可信宿主根据本轮明确要求提供。"""
    global _service
    with request_context(), tracing_context(enabled=False):
        settings = get_settings().development
        if CHILD_MARKER in os.environ or not settings.enabled:
            _logger.warning("开发入口未启用或拒绝递归调用")
            return RouteResult(status="unavailable", message="开发调用已关闭或禁止递归调用。")
        with _lock:
            if _service is None:
                _service = _DevelopmentService(settings)
        return _service.router.route(
            text,
            role_models=_service.models,
            allow_execution=execute is True and settings.allow_writes,
        )
