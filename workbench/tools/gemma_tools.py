"""Gemma 单次角色调用的工具目录和受限执行入口。"""

import logging
from collections.abc import Callable
from pathlib import Path
from time import perf_counter
from typing import Any, TypedDict

from workbench.agents import Role
from workbench.logger import log_event
from workbench.logger.tool_names import dynamic_failure_reason
from workbench.workflow.intent.task_state import MonitoringInterruptedError

from . import agent_tools
from .tool_reply import decode_reply

_ACTIONS = frozenset(
    {
        "read_batch",
        "inspect_code",
        "search_code",
        "git_status",
        "git_diff",
        "check_diff",
        "run_tests",
    }
)


class _ToolLabels(TypedDict):
    role: Role
    tool: str
    tool_name: str
    item_id: str


class GemmaTools:
    """仅暴露当前角色已注册的子集。每次角色调用独立创建，不共享验证结论。"""

    def __init__(
        self,
        executable: str,
        root: Path,
        role: Role,
        *,
        test_targets: tuple[str, ...],
        guard: Callable[[], None],
    ) -> None:
        if not isinstance(role, Role) or type(test_targets) is not tuple:
            raise ValueError("工具角色或验证权限无效")
        self._executable = executable
        self._root = root
        self._role = role
        self._targets = frozenset(test_targets) if role is Role.TEST_ENGINEER else frozenset()
        self._pending = set(self._targets)
        self._passed: set[str] = set()
        self._guard = guard
        self._calls = 0
        self.schemas: dict[str, dict[str, Any]] = {}
        catalog = {}
        for group in agent_tools.tool_specs(bool(self._targets), role):
            tools = group["tools"]
            if not isinstance(tools, list):
                raise ValueError("工具目录无效")
            for spec in tools:
                name = spec["name"]
                if name not in _ACTIONS:
                    continue
                schema = spec["inputSchema"]
                self.schemas[name] = schema
                required = schema.get("required", ())
                params = ",".join(
                    key if key in required else key + "?" for key in schema["properties"]
                )
                catalog[name] = f"{name}({params}) {spec['description']}"
        if self._targets:
            catalog["run_tests"] += " 仅允许以下目标，请一次传入全部路径 " + "、".join(test_targets)
        self._names = tuple(catalog)
        self._catalog = (
            "参数用 JSON 对象，无参数用 {}。? 可省，items 为字符串数组。路径相对项目根目录。\n"
            + "\n".join(catalog.values())
        )

    @property
    def names(self) -> tuple[str, ...]:
        return self._names

    @property
    def catalog(self) -> str:
        return self._catalog

    @property
    def has_verified(self) -> bool:
        return bool(self._targets) and self._passed == self._targets

    def invoke(self, name: str, arguments: dict[str, Any]) -> str:
        """业务错误作为结构化结果返回。结果未知时立即中断，不向模型发送回执。"""
        if type(name) is not str or name not in self._names:
            raise ValueError("工具未授权")
        is_verification = agent_tools.is_verification(name)
        targets: list[str] = []
        if is_verification:
            path = arguments.get("path")
            paths = [path] if isinstance(path, str) else path
            if (
                set(arguments) != {"path"}
                or not isinstance(paths, list)
                or not paths
                or any(type(item) is not str or item not in self._pending for item in paths)
                or len(set(paths)) != len(paths)
            ):
                raise ValueError("测试范围未授权或目标已执行")
            # 调用前占用目标。失败或中断后不可重跑，也不能由另一项成功覆盖。
            targets = paths
            self._pending.difference_update(targets)
        self._guard()
        self._calls += 1
        labels = _ToolLabels(
            role=self._role, tool="dynamic_tool_call", tool_name=name, item_id=f"item_{self._calls}"
        )
        started = perf_counter()
        log_event("tool.started", "工具调用开始", **labels)
        is_confirmed = False
        try:
            self._guard()
            try:
                reply = agent_tools.call_tool(
                    self._executable,
                    self._root,
                    is_verification,
                    name,
                    arguments,
                    guard=self._guard,
                )
                body = decode_reply(name, reply)
            except (ValueError, LookupError, TypeError, RecursionError):
                raise MonitoringInterruptedError("工具回执无效") from None
            self._guard()
            if (
                agent_tools.must_stop(name, reply)
                or (is_verification and body.truncated)
                or agent_tools.redact_source(body.text) != body.text
            ):
                raise MonitoringInterruptedError("工具结果无法确认")
            elapsed_ms = (perf_counter() - started) * 1000
            if body.status == "error":
                reason = dynamic_failure_reason(
                    dict(type="dynamicToolCall", namespace="jobpilot", tool=name, **reply)
                )
                log_event(
                    "tool.failed",
                    "工具调用失败",
                    level=logging.ERROR,
                    failure_reason=reason,
                    elapsed_ms=elapsed_ms,
                    **labels,
                )
            else:
                log_event("tool.completed", "工具调用完成", elapsed_ms=elapsed_ms, **labels)
            is_confirmed = True
        finally:
            if not is_confirmed:
                log_event(
                    "tool.unconfirmed",
                    "工具调用结束，结果未确认",
                    elapsed_ms=(perf_counter() - started) * 1000,
                    **labels,
                )
            self._guard()
        if is_verification and body.status == "ok":
            self._passed.update(targets)
        return body.model_dump_json(exclude_none=True)
