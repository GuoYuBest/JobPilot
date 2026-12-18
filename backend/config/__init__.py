"""JobPilot 后端配置入口。"""

from threading import Lock

from .settings import (
    REASONING_EFFORTS,
    AssistTask,
    DevelopmentContextSettings,
    DevelopmentLogSettings,
    DevelopmentSettings,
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
    "AssistTask",
    "DevelopmentContextSettings",
    "DevelopmentLogSettings",
    "DevelopmentSettings",
    "LoggingSettings",
    "ReasoningEffort",
    "ReasoningSettings",
    "Settings",
    "get_assist_llm",
    "get_development_settings",
    "get_local_llm",
    "get_settings",
    "load_settings",
]

_lock = Lock()
_active: Settings | None = None
_development: DevelopmentSettings | None = None
_local_models: LocalModels | None = None


def _get_local_models() -> LocalModels:
    """Web 辅助与只读历史摘要共享任务映射，首次使用时才加载。"""
    global _local_models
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
    with _lock:
        if _development is None:
            if _active is not None:
                return _active.development
            _development = load_development_settings()
        return _development


def get_settings() -> Settings:
    """后端启动入口。首次调用加载项目配置并初始化日志，进程内共享只读实例。"""
    global _active
    with _lock:
        if _active is None:
            _active = load_settings(configure_logs=True)
        return _active
