"""仅对本机同源浏览器提供开发监测、只读事件和原任务决策接口。"""

from .monitor_api import create_app

__all__ = ["create_app"]
