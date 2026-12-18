"""本机开发 Agent 监测与原任务定位。"""

from workbench.logger.llm_log import REQUEST_ID_PATTERN

DEFAULT_PORT = 8765


def get_monitor_url(request_id: str | None) -> str | None:
    """仅为完整有效的请求编号生成本机定位链接。"""
    if not request_id or request_id == "-" or not REQUEST_ID_PATTERN.fullmatch(request_id):
        return None
    return f"http://127.0.0.1:{DEFAULT_PORT}/#request={request_id}"
