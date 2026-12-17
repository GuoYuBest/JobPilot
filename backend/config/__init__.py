"""JobPilot 后端配置入口。"""

from threading import Lock

from .settings import (
    DevelopmentContextSettings,
    DevelopmentLogSettings,
    DevelopmentSettings,
    LoggingSettings,
    Settings,
    load_development_settings,
    load_settings,
)

__all__ = [
    "DevelopmentContextSettings",
    "DevelopmentLogSettings",
    "DevelopmentSettings",
    "LoggingSettings",
    "Settings",
    "get_development_settings",
    "get_settings",
    "load_settings",
]

_lock = Lock()
_active: Settings | None = None
_development: DevelopmentSettings | None = None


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
