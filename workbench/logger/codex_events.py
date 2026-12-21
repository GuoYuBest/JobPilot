"""将 Codex CLI 的公开 JSONL 事件投影为白名单字段，不转发任何正文。"""

import json
import logging
from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import TypedDict

from .command_labels import parse_command
from .event_labels import TOOL_TYPES, classify_tool_failure, extract_tool_name
from .llm_log import ITEM_ID_PATTERN, log_event
from .swe_usage import Sample
from .tool_names import dynamic_failure_reason

_TOKEN_FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
)


class _ToolFields(TypedDict, total=False):
    tool: str
    tool_name: str
    tool_action: str
    failure_reason: str
    item_id: str
    file_count: int
    exit_code: int


class CodexEvents:
    """每次 CLI 调用独立统计活动与终态，不保存事件正文。"""

    def __init__(self, role: StrEnum | None) -> None:
        self.role = role
        self.event_count = 0
        self.has_completed = False
        self.has_failed = False
        self._has_warned = False

    def _warn_invalid(self) -> None:
        if not self._has_warned:
            self._has_warned = True
            log_event(
                "stream.warning",
                "Codex 事件格式无效，已跳过",
                level=logging.WARNING,
                role=self.role,
            )

    def handle_line(self, line: bytes) -> None:
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            self._warn_invalid()
            return
        kind = event.get("type") if isinstance(event, dict) else None
        if not isinstance(kind, str) or not kind:
            self._warn_invalid()
            return
        if kind == "thread.started":
            log_event("codex.started", "Codex 会话已启动", role=self.role)
        elif kind == "turn.started":
            log_event("turn.started", "Codex 开始处理", role=self.role)
        elif kind == "turn.completed":
            usage = event.get("usage", {})
            if not isinstance(usage, dict):
                self._warn_invalid()
                usage = {}
            self.complete_turn(usage)
            return
        elif kind == "turn.failed":
            self.has_failed = True
            log_event("turn.failed", "Codex 本轮失败", level=logging.ERROR, role=self.role)
        elif kind == "error":
            log_event("codex.error", "Codex 报告错误", level=logging.ERROR, role=self.role)
        elif kind in ("item.started", "item.updated", "item.completed"):
            item = event.get("item")
            if not isinstance(item, dict) or not isinstance(item.get("type"), str):
                self._warn_invalid()
                return
            if kind != "item.updated" and item["type"] in TOOL_TYPES:
                self._log_tool(kind, item["type"], item)
            elif item["type"] == "error":
                log_event(
                    "codex.warning", "Codex 报告非致命错误", level=logging.WARNING, role=self.role
                )
        self.event_count += 1

    def complete_turn(self, usage: Mapping[str, object], *, samples: Sequence[Sample] = ()) -> None:
        """仅信任宿主传入的逐响应样本，CLI JSON 只提供原有轮次总量。"""
        counts = {
            key: count
            for key in _TOKEN_FIELDS
            if type(count := usage.get(key)) is int and 0 <= count < 2**63
        }
        if samples:
            totals = {
                "input_tokens": sum(sample.input_tokens for sample in samples),
                "cached_input_tokens": sum(sample.cached_input_tokens for sample in samples),
                "output_tokens": sum(sample.output_tokens for sample in samples),
            }
            if all(counts.get(key) == value and value < 2**53 for key, value in totals.items()):
                first = samples[0]
                counts.update(
                    first_input_tokens=first.input_tokens,
                    first_cached_input_tokens=first.cached_input_tokens,
                    responses=len(samples),
                )
        self.has_completed = True
        log_event("turn.completed", "Codex 本轮结束", role=self.role, exc_info=False, **counts)
        self.event_count += 1

    def _log_tool(self, kind: str, tool: str, item: dict[str, object]) -> None:
        fields: _ToolFields = {"tool": tool}
        if tool == "command_execution":
            name, action = parse_command(item.get("command"))
            if action:
                fields["tool_action"] = action
        else:
            name = extract_tool_name(tool, item)
        if name:
            fields["tool_name"] = name
        item_id = item.get("id")
        if isinstance(item_id, str) and ITEM_ID_PATTERN.fullmatch(item_id):
            fields["item_id"] = item_id
        if kind == "item.started":
            log_event("tool.started", "工具调用开始", role=self.role, **fields)
            return

        code = item.get("exit_code") if tool == "command_execution" else None
        if type(code) is int and -(2**31) <= code < 2**31:
            fields["exit_code"] = code
        changes = item.get("changes")
        if tool == "file_change" and isinstance(changes, list):
            fields["file_count"] = len(changes)

        # item.completed 仅表示工具已结束，非零退出码或失败状态优先。
        status = item.get("status")
        dynamic_failure = dynamic_failure_reason(item)
        if (
            status in ("failed", "interrupted")
            or fields.get("exit_code", 0) != 0
            or item.get("error") is not None
            or dynamic_failure is not None
        ):
            fields["failure_reason"] = (
                classify_tool_failure(item)
                if status == "interrupted" or dynamic_failure in (None, "原因未识别")
                else dynamic_failure
            )
            log_event("tool.failed", "工具调用失败", level=logging.ERROR, role=self.role, **fields)
        elif status == "completed" and (code is None or "exit_code" in fields):
            log_event("tool.completed", "工具调用完成", role=self.role, **fields)
        else:
            log_event("tool.unconfirmed", "工具调用结束，结果未确认", role=self.role, **fields)
