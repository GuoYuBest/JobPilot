"""SWE 两个入口共用的工具分类、独立计时和可见返回量。"""

import json
from dataclasses import dataclass
from typing import Any, Literal

from langchain_core.messages.utils import count_tokens_approximately

from workbench.logger.command_labels import classify_read, command_actions
from workbench.logger.tool_names import TOOL_SUBTYPES, dynamic_failure_reason, standard_tool_name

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


SUBTYPE_STAGES: dict[str, ToolStage] = {
    "file_search": "search",
    "text_search": "search",
    "directory": "search",
    "web_search": "search",
    "search_other": "search",
    "source": "read",
    "document": "read",
    "config": "read",
    "file_read": "read",
    "git_read": "read",
    "path_check": "read",
    "read_other": "read",
    "patch": "edit",
    "file_edit": "edit",
    "format": "edit",
    "edit_other": "edit",
    "tests": "verify",
    "lint": "verify",
    "typecheck": "verify",
    "diff_check": "verify",
    "build": "verify",
    "verify_other": "verify",
    "git": "other",
    "environment": "other",
    "other_tool": "other",
}


def _action_subtype(action: str) -> str:
    if action in {"rg --files", "git ls-files"}:
        return "file_search"
    if action in {"rg", "grep", "Select-String", "git grep"}:
        return "text_search"
    if action in {"ls", "Get-ChildItem"}:
        return "directory"
    if action in {"git show", "git status", "git diff", "git log"}:
        return "git_read"
    if action in {"Get-Item", "Test-Path", "Get-Location"}:
        return "path_check"
    if action in {
        "Set-Content",
        "Add-Content",
        "New-Item",
        "Remove-Item",
        "Move-Item",
        "Copy-Item",
    }:
        return "file_edit"
    if action.endswith("ruff format"):
        return "format"
    if action.endswith(("pytest", "-m unittest")) or action in {
        "npm test",
        "npm run test",
        "node --test",
    }:
        return "tests"
    if action.endswith(("ruff check", "ruff format --check")) or action == "npm run lint":
        return "lint"
    if action.endswith("mypy") or action in {"tsc", "npx tsc", "npm run typecheck"}:
        return "typecheck"
    if action == "git diff --check":
        return "diff_check"
    if action == "npm run build":
        return "build"
    if action.startswith("npm run ") or action.endswith("ruff") or action == "uv lock --check":
        return "verify_other"
    if action.startswith("git"):
        return "git"
    if action in {
        "Get-Command",
        "Get-Process",
        "Get-Date",
        "Set-Location",
        "uv sync",
        "npm ci",
        "npm install",
    }:
        return "environment"
    return "other_tool"


def display_actions(labels: list[str]) -> list[str]:
    """Git 检索和检查与普通命令共用子类，摘要保留一个 Git 标签供工具分组。"""
    unique = list(dict.fromkeys(labels))
    visible = unique[:3]
    git = next((label for label in unique if label.startswith("git ") or label == "git"), None)
    if git and git not in visible:
        visible[-1] = git
    return visible


def _command_labels(item: dict[str, Any]) -> tuple[list[str], set[str]]:
    reads: set[str] = set()
    labels = command_actions(item.get("command"), read_kinds=reads)
    subtypes = {_action_subtype(a) for a in labels if a not in {"Get-Content", "cat"}}
    actions = item.get("commandActions")
    if isinstance(actions, list):
        for action in actions:
            if not isinstance(action, dict):
                continue
            kind = action.get("type")
            if kind == "read":
                path = action.get("path") or action.get("name")
                if path or not reads:
                    reads.add(classify_read(path))
            elif kind == "listFiles":
                subtypes.add("directory")
            elif kind == "search" and not subtypes.intersection({"text_search", "file_search"}):
                subtypes.add("text_search")
    return labels, (subtypes | reads) or {"other_tool"}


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


def estimate_output_tokens(text: str) -> int:
    """扣除同一种空消息的角色和封装开销，估算不进入实际用量。"""
    return count_tokens_approximately([text]) - _EMPTY_TOKENS


@dataclass(slots=True)
class ToolReading:
    """仅保留白名单操作和计量。开始时就绑定响应，完成事件只补充同一条。"""

    kind: ToolKind
    stages: list[ToolStage]
    actions: list[str]
    subtypes: list[str]
    status: ToolStatus = "incomplete"
    elapsed_ms: int | None = None
    timing: Timing | None = None
    output_chars: int | None = None
    output_bytes: int | None = None
    estimated_tokens: int | None = None

    @classmethod
    def from_item(cls, item: dict[str, Any]) -> "ToolReading":
        kind = item["type"]
        labels: list[str] = []
        if kind == "commandExecution":
            labels, subtypes = _command_labels(item)
        elif kind == "fileChange":
            subtypes = {"patch"}
        elif kind == "webSearch":
            subtypes = {"web_search"}
        elif name := standard_tool_name(item):
            subtypes = set(TOOL_SUBTYPES[name])
        else:
            subtypes = {"other_tool"}
        stages = {SUBTYPE_STAGES[subtype] for subtype in subtypes}
        return cls(kind, sorted(stages), display_actions(labels), sorted(subtypes))

    def complete(self, item: dict[str, Any], observed_ms: int | None) -> None:
        status = item.get("status")
        code = item.get("exitCode")
        if status == "declined":
            self.status = "declined"
        elif (
            status in ("failed", "interrupted")
            or item.get("error") is not None
            or dynamic_failure_reason(item) is not None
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
            tokens = estimate_output_tokens(text)
        except (ValueError, TypeError, RecursionError, OverflowError):
            # 不完整或无法编码的返回内容不影响该工具的其他计量。
            return
        self.output_chars, self.output_bytes, self.estimated_tokens = len(text), size, tokens
