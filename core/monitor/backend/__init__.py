"""仅对本机浏览器提供开发监控页面和只读事件接口。"""

from .monitor_api import create_app

__all__ = ["create_app"]
