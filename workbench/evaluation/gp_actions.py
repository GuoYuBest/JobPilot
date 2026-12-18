"""只汇总工作台 GP 请求中有首尾证据的串行工具调用。"""

from backend.config import get_development_settings
from workbench.logger.llm_log import REQUEST_ID_PATTERN, get_llm_log_directory
from workbench.monitor.backend.event_feed import iter_history
from workbench.monitor.backend.monitor_events import MonitorEvent

_NAMES = {
    ("dynamic_tool_call", "inspect_code"): "inspect_code",
    ("dynamic_tool_call", "read_batch"): "read_batch",
    ("file_change", None): "file_change",
    ("dynamic_tool_call", "run_tests"): "run_tests",
    ("dynamic_tool_call", "git_diff"): "git_diff",
}
GP_ACTION_NAMES = frozenset(_NAMES.values())


def read_gp_actions(request_id: str, tools: int) -> list[dict[str, str | int | float]] | None:
    """逐项核对工具证据与阶段总数。仅有完整请求能证明零调用。"""
    if (
        not isinstance(request_id, str)
        or request_id == "-"
        or not REQUEST_ID_PATTERN.fullmatch(request_id)
        or type(tools) is not int
        or tools < 0
    ):
        return None
    totals: dict[str, tuple[int, int, float]] = {}
    pending: MonitorEvent | None = None
    has_started = has_finished = False
    try:
        folder = get_llm_log_directory(get_development_settings().logging)
        for event in iter_history(folder):
            if event is None:
                # 损坏行无法归属。只在目标请求区间内拒绝归档。
                if has_started and not has_finished:
                    return None
                continue
            if event.request_id != request_id:
                continue
            if event.event == "request.started":
                if has_started:
                    return None
                has_started = True
                continue
            if event.event == "request.finished":
                if not has_started or has_finished or pending is not None:
                    return None
                has_finished = True
                continue
            if not event.event.startswith("tool."):
                continue
            name = _NAMES.get((event.tool or "", event.tool_name))
            if not has_started or has_finished or not name or event.role is None:
                return None
            if event.event == "tool.started":
                if pending is not None:
                    return None
                pending = event
                continue
            if (
                event.event not in ("tool.completed", "tool.failed")
                or pending is None
                or pending.role != event.role
                or pending.item_id != event.item_id
                or pending.tool != event.tool
                or pending.tool_name != event.tool_name
                or event.elapsed_ms is None
                or (event.event == "tool.completed" and event.exit_code)
            ):
                return None
            pending = None
            calls, failed, elapsed = totals.get(name, (0, 0, 0.0))
            totals[name] = (
                calls + 1,
                failed + int(event.event == "tool.failed"),
                elapsed + event.elapsed_ms,
            )
    except (OSError, RuntimeError, ValueError):
        return None
    if not has_finished or sum(row[0] for row in totals.values()) != tools:
        return None
    return [
        dict(name=name, calls=calls, failed=failed, elapsed_ms=elapsed)
        for name, (calls, failed, elapsed) in totals.items()
    ]
