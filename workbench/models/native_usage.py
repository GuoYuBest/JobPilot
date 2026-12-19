"""单进程 JP-001 直连。父子各用独立累计基线，只有根线程能结束作答。"""

from dataclasses import dataclass
from typing import Any

from workbench.logger.swe_usage import TurnMeter, start_meter

_MEASURED = {
    "item/started",
    "item/completed",
    "thread/tokenUsage/updated",
    "item/commandExecution/terminalInteraction",
}


@dataclass
class _Child:
    turn_id: str
    meter: TurnMeter
    is_done: bool = False


class NativeUsage:
    """一个专用临时 App Server 只允许一个根请求和两个单轮子线程。"""

    def __init__(self, meter: TurnMeter) -> None:
        self._root = meter
        self._children: dict[str, _Child] = {}
        self._declared: set[str] = set()
        self._is_finished = False

    def observe(self, method: str, params: dict[str, Any], root: str, turn: str) -> None:
        # 部分 CLI 只通知子轮生命周期，不发子线程元数据。有显式归属时必须一致。
        if method == "thread/started":
            thread = params["thread"]
            if root and thread["id"] != root:
                if thread.get("parentThreadId") not in (None, root):
                    raise ValueError("原生子线程来源不符")
                self._declared.add(thread["id"])
            return
        if method not in _MEASURED and method not in (
            "turn/started",
            "turn/completed",
            "model/rerouted",
            "error",
        ):
            return
        key = params.get("threadId")
        if not root or not isinstance(key, str) or not key.strip() or self._is_finished:
            raise ValueError("原生线程事件缺少归属或已结束")
        if method == "model/rerouted" or (method == "error" and not params.get("willRetry")):
            raise ValueError("原生线程发生改派或执行失败")
        if key == root:
            if method in _MEASURED and (not turn or params.get("turnId") != turn):
                raise ValueError("原生主线程轮次不符")
            return
        child = self._children.get(key)
        if method in ("turn/started", "turn/completed"):
            record = params["turn"]
            turn_id = record["id"]
            # CLI 可将子线程首轮作为独立调用链起点。跨线程引用只能指向本次根轮。
            if not turn or record.get("rootTurnId") not in (None, turn, turn_id):
                raise ValueError("原生子线程根轮次不符")
            if method == "turn/started":
                if (
                    child
                    or len(self._children) >= 2
                    or not isinstance(turn_id, str)
                    or not turn_id.strip()
                ):
                    raise ValueError("原生子线程数量或轮次异常")
                self._children[key] = _Child(turn_id, start_meter("direct", clock=self._root.clock))
                return
            if (
                not child
                or child.is_done
                or child.turn_id != turn_id
                or record["status"] != "completed"
            ):
                raise ValueError("原生子线程未正常结束")
            child.is_done = True
        elif not child or child.is_done or params.get("turnId") != child.turn_id:
            raise ValueError("原生子线程事件与轮次不符")
        elif method in _MEASURED:
            child.meter.observe(method, params)

    def finish(self, usage: dict[str, Any]) -> None:
        if (
            self._is_finished
            or len(self._children) != 2
            or not self._declared.issubset(self._children)
            or not all(c.is_done for c in self._children.values())
        ):
            raise ValueError("未确认两个原生子线程均已结束")
        meters = [self._root, *(c.meter for c in self._children.values())]
        if not all(
            m.is_complete
            and m.has_reliable_trace
            and m.has_reliable_first
            and m.tool_counts is not None
            and all(tool.status != "incomplete" for group in m.response_tools for tool in group)
            for m in meters
        ):
            raise ValueError("原生线程计量不完整")
        for field in ("input_tokens", "cached_input_tokens", "output_tokens"):
            if usage.get(field) != sum(getattr(s, field) for s in self._root.samples):
                raise ValueError("原生主线程计量不符")
            usage[field] = sum(getattr(s, field) for m in meters for s in m.samples)
        # 不能把主线程的可选分项当作三线程合计。
        usage.pop("reasoning_output_tokens", None)
        usage.pop("cache_write_input_tokens", None)
        self._is_finished = True
