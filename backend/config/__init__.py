"""JobPilot 后端配置入口。"""

from threading import Lock

from .settings import DevelopmentSettings, LoggingSettings, Settings, load_settings

__all__ = ["DevelopmentSettings", "LoggingSettings", "Settings", "get_settings", "load_settings"]

_lock = Lock()
_active: Settings | None = None


def get_settings() -> Settings:
    """后端启动入口。首次调用加载项目配置并初始化日志，进程内共享只读实例。"""
    global _active
    with _lock:
        if _active is None:
            _active = load_settings(configure_logs=True)
        return _active
