"""SWE 两个入口共用的工具分类、独立计时和可见返回量。"""

import json
from dataclasses import dataclass
from typing import Any, Literal

from langchain_core.messages.utils import count_tokens_approximately

from core.logger.command_labels import command_actions

type ToolKind = Literal[
    "commandExecution",
    "fileChange",
    "mcpToolCall",
    "dynamicToolCall",
    "webSearch",
    "collabAgentToolCall",
]
type ToolStage = Literal["search", "read", "edit", "verify", "other"]
type StageName = Literal[ToolStage, "mixed", "final"]
type ToolStatus = Literal["completed", "failed", "declined", "unknown", "incomplete"]
type Timing = Literal["reported", "observed"]

TOOL_TYPES = {
    "commandExecution": "command_execution",
    "fileChange": "file_change",
    "mcpToolCall": "mcp_tool_call",
    "dynamicToolCall": "dynamic_tool_call",
    "webSearch": "web_search",
    "collabAgentToolCall": "collab_tool_call",
}


def response_stage(stages: set[ToolStage]) -> StageName:
    if len(stages) > 1:
        return "mixed"
    return next(iter(stages), "final")


def _action_stage(action: str) -> ToolStage:
    if action in {
        "rg",
        "rg --files",
        "grep",
        "Select-String",
        "git grep",
        "git ls-files",
        "ls",
        "Get-ChildItem",
    }:
        return "search"
    if action in {
        "Get-Content",
        "cat",
        "git show",
        "git status",
        "git diff",
        "git log",
        "Get-Item",
        "Test-Path",
        "Get-Location",
    }:
        return "read"
    if action in {
        "Set-Content",
        "Add-Content",
        "New-Item",
        "Remove-Item",
        "Move-Item",
        "Copy-Item",
    } or action.endswith("ruff format"):
        return "edit"
    if action.startswith(
        ("npm run ", "npm test", "node --test", "tsc", "npx tsc", "git diff --check")
    ) or (set(action.split()) & {"pytest", "mypy", "ruff"}):
        return "verify"
    return "other"


def _stages(item: dict[str, Any], labels: list[str]) -> set[ToolStage]:
    kind = item.get("type")
    if kind == "fileChange":
        return {"edit"}
    if kind == "webSearch":
        return {"search"}
    if kind == "commandExecution":
        stages = {_action_stage(a) for a in labels}
        actions = item.get("commandActions")
        if isinstance(actions, list):
            for action in actions:
                if not isinstance(action, dict):
                    continue
                if action.get("type") == "read":
                    stages.add("read")
                elif action.get("type") in ("listFiles", "search"):
                    stages.add("search")
        return stages or {"other"}
    return {"other"}


def _text_blocks(blocks: object, kind: str) -> str | None:
    if not isinstance(blocks, list):
        return None
    parts: list[str] = []
    for block in blocks:
        if isinstance(block, dict) and block.get("type") in (
            "image",
            "audio",
            "inputImage",
            "inputAudio",
        ):
            continue
        if not isinstance(block, dict) or block.get("type") != kind:
            return None
        text = block.get("text")
        if not isinstance(text, str):
            return None
        parts.append(text)
    return "".join(parts) if parts or not blocks else None


def _output(item: dict[str, Any]) -> str | None:
    # 只取返回，不把命令、文件补丁、查询和工具参数算作工具输出。
    kind = item["type"]
    if kind == "commandExecution":
        text = item.get("aggregatedOutput")
        return text if isinstance(text, str) else None
    if kind == "dynamicToolCall":
        return _text_blocks(item.get("contentItems"), "inputText")
    if kind == "mcpToolCall":
        result = item.get("result")
        if isinstance(result, dict):
            content = result.get("content")
            if content == [] and result.get("structuredContent") is not None:
                return json.dumps(result["structuredContent"], **_JSON)
            return _text_blocks(content, "text")
    if kind == "webSearch" and isinstance(item.get("results"), list):
        return json.dumps(item["results"], **_JSON)
    return None


_JSON: dict[str, Any] = dict(ensure_ascii=False, separators=(",", ":"), allow_nan=False)
_EMPTY_TOKENS = count_tokens_approximately([""])


@dataclass(slots=True)
class ToolReading:
    """仅保留白名单操作和计量。开始时就绑定响应，完成事件只补充同一条。"""

    kind: ToolKind
    stages: list[ToolStage]
    actions: list[str]
    status: ToolStatus = "incomplete"
    elapsed_ms: int | None = None
    timing: Timing | None = None
    output_chars: int | None = None
    output_bytes: int | None = None
    estimated_tokens: int | None = None

    @classmethod
    def from_item(cls, item: dict[str, Any]) -> "ToolReading":
        kind = item["type"]
        labels = command_actions(item.get("command")) if kind == "commandExecution" else []
        return cls(kind, sorted(_stages(item, labels)), labels[:3])

    def complete(self, item: dict[str, Any], observed_ms: int | None) -> None:
        status = item.get("status")
        code = item.get("exitCode")
        if status == "declined":
            self.status = "declined"
        elif (
            status in ("failed", "interrupted")
            or item.get("error") is not None
            or item.get("success") is False
            or (type(code) is int and code != 0)
        ):
            self.status = "failed"
        elif (
            status == "completed"
            or item.get("success") is True
            or (type(code) is int and code == 0)
        ):
            self.status = "completed"
        else:
            self.status = "unknown"
        duration = item.get("durationMs")
        if type(duration) is int and 0 <= duration < 2**53:
            self.elapsed_ms, self.timing = duration, "reported"
        elif observed_ms is not None:
            self.elapsed_ms, self.timing = observed_ms, "observed"
        try:
            text = _output(item)
            if text is None:
                return
            size = len(text.encode("utf8"))
            # 扣除同一种空消息的角色和封装开销，估算不进入实际用量。
            tokens = count_tokens_approximately([text]) - _EMPTY_TOKENS
        except (ValueError, TypeError, RecursionError, OverflowError):
            # 不完整或无法编码的返回内容不影响该工具的其他计量。
            return
        self.output_chars, self.output_bytes, self.estimated_tokens = len(text), size, tokens
