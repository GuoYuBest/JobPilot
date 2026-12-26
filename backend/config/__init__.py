"""JobPilot 后端配置入口。"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from threading import RLock
from typing import Literal

from .model_preferences import (
    ModelPreferences,
    ModelPreferencesConflictError,
    read_model_preferences,
    write_model_preferences,
)
from .settings import (
    REASONING_EFFORTS,
    AgentProvider,
    AssistTask,
    DevelopmentContextSettings,
    DevelopmentLogSettings,
    DevelopmentSettings,
    GemmaStages,
    LlmSettings,
    LocalModels,
    LoggingSettings,
    ReasoningEffort,
    ReasoningSettings,
    Settings,
    load_development_settings,
    load_local_models,
    load_settings,
)

__all__ = [
    "REASONING_EFFORTS",
    "AgentProvider",
    "AssistTask",
    "DevelopmentContextSettings",
    "DevelopmentLogSettings",
    "DevelopmentSettings",
    "DevelopmentSnapshot",
    "GemmaStages",
    "LoggingSettings",
    "ModelPreferences",
    "ModelPreferencesConflictError",
    "ReasoningEffort",
    "ReasoningSettings",
    "Settings",
    "capture_development_snapshot",
    "get_assist_llm",
    "get_development_settings",
    "get_local_llm",
    "get_settings",
    "load_settings",
    "read_model_preferences",
    "save_model_preferences",
    "use_development_snapshot",
]

_lock = RLock()
_active: Settings | None = None
_development: DevelopmentSettings | None = None
_local_models: LocalModels | None = None


@dataclass(frozen=True, slots=True)
class DevelopmentSnapshot:
    development: DevelopmentSettings
    local_models: LocalModels | None


_snapshot: ContextVar[DevelopmentSnapshot | None] = ContextVar(
    "development_settings_snapshot", default=None
)


def save_model_preferences(
    *,
    agent_provider: Literal["codex"],
    assistant_model: str | None,
    gemma_stages: GemmaStages,
    revision: str,
) -> ModelPreferences:
    """只替换模型偏好快照，已开始的调用继续持有原配置。"""
    global _active, _development, _local_models
    with _lock:
        saved, config = write_model_preferences(
            agent_provider=agent_provider,
            assistant_model=assistant_model,
            gemma_stages=gemma_stages,
            revision=revision,
        )
        development = {
            "agent_provider": saved.agent_provider,
            "project_retrieval": config.development.project_retrieval,
            "gemma_stages": config.development.gemma_stages,
        }
        default = {"default_model": config.assistance.default_model}
        if _development is not None:
            _development = _development.model_copy(update=development)
        if _active is not None:
            _active = _active.model_copy(
                update={
                    "development": _active.development.model_copy(update=development),
                    "assistance": _active.assistance.model_copy(update=default),
                }
            )
        if _local_models is not None:
            _local_models = _local_models.model_copy(
                update={"assistance": _local_models.assistance.model_copy(update=default)}
            )
        return saved


def _get_local_models() -> LocalModels:
    """Web 辅助与只读历史摘要共享任务映射，首次使用时才加载。"""
    global _local_models
    snapshot = _snapshot.get()
    if snapshot is not None:
        if snapshot.local_models is None:
            raise ValueError("本次请求的辅助模型配置不可用")
        return snapshot.local_models
    with _lock:
        if _local_models is None:
            _local_models = _active if _active is not None else load_local_models()
        return _local_models


def get_local_llm() -> LlmSettings:
    """工作台本机 Agent 直接使用 llm，不应用辅助任务的模型覆盖。"""
    return _get_local_models().llm


def get_assist_llm(task: AssistTask) -> LlmSettings:
    return _get_local_models().for_task(task)


def get_development_settings() -> DevelopmentSettings:
    """复用已有配置，单独启动开发工具时不初始化业务服务及其日志。"""
    global _development
    snapshot = _snapshot.get()
    if snapshot is not None:
        return snapshot.development
    with _lock:
        if _development is None:
            if _active is not None:
                return _active.development
            _development = load_development_settings()
        return _development


def capture_development_snapshot() -> DevelopmentSnapshot:
    """同时固定开发设置与辅助模型，保留辅助配置的按需错误语义。"""
    with _lock:
        development = get_development_settings()
        try:
            models = _get_local_models()
        except (OSError, ValueError):
            models = None
        return DevelopmentSnapshot(development, models)


@contextmanager
def use_development_snapshot(snapshot: DevelopmentSnapshot) -> Iterator[None]:
    token = _snapshot.set(snapshot)
    try:
        yield
    finally:
        _snapshot.reset(token)


def get_settings() -> Settings:
    """后端启动入口。首次调用加载项目配置并初始化日志，进程内共享只读实例。"""
    global _active
    with _lock:
        if _active is None:
            _active = load_settings(configure_logs=True)
        return _active
