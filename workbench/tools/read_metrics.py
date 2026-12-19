"""SWE 模型发起的搜读。只累计宿主准备发送的回执，不保留选择项或正文。"""

from collections import Counter, defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from workbench.agents import Role
from workbench.logger.tool_names import TOOL_ERROR_CODES
from workbench.retrieval.index import _is_test

from . import source_tools
from .tool_reply import decode_reply
from .tool_scope import ToolError

_TOOLS = {"read_batch", "inspect_code", "search_code"}
_SELECTORS = {"file", "lines", "symbol", "heading", "continuation", "unknown"}
_SOURCES = {"source", "test", "document", "other", "unknown"}
_GAPS = {"file", "batch", "search", "line", "unknown"}
_MAX = 2**53 - 1
type _Counts = dict[str, Annotated[int, Field(gt=0, le=_MAX)]]


class ReadRequests(BaseModel):
    """按工具调用、请求项和截断段分别统计。错误批次只计首个错误码。"""

    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    tools: _Counts
    selectors: _Counts
    sources: _Counts
    errors: _Counts
    gaps: _Counts
    truncated: int = Field(ge=0, le=_MAX)
    empty: int = Field(ge=0, le=_MAX)

    @model_validator(mode="after")
    def check_counts(self) -> Self:
        total = sum(self.tools.values())
        items = sum(self.selectors.values())
        if (
            not self.tools.keys() <= _TOOLS
            or not self.selectors.keys() <= _SELECTORS
            or not self.sources.keys() <= _SOURCES
            or not self.errors.keys() <= TOOL_ERROR_CODES - {"check_failed"}
            or not self.gaps.keys() <= _GAPS
            or not 0 < total <= _MAX
            or self.empty + sum(self.errors.values()) > total
            or not self.truncated <= sum(self.gaps.values()) <= 8 * self.truncated
            or self.truncated + self.empty > total
            or self.gaps.get("unknown", 0) > self.truncated
            or items != sum(self.sources.values())
            or items < total - self.tools.get("search_code", 0)
            or items > 8 * self.tools.get("read_batch", 0) + 7 * self.tools.get("inspect_code", 0)
        ):
            raise ValueError("搜读请求统计不一致")
        return self


def _classify_item(root: Path, item: object) -> tuple[str, str]:
    if not isinstance(item, str):
        return "unknown", "unknown"
    if item.startswith("@more-"):
        return "continuation", "unknown"
    try:
        path, marker, selector = source_tools._split_item(root, item)
    except ToolError:
        return "unknown", "unknown"
    if not marker:
        kind = "file"
    elif marker == "#":
        kind = "heading"
    else:
        kind = "lines" if source_tools._RANGE.fullmatch(selector) else "symbol"
    if path.endswith(".md"):
        return kind, "document"
    if _is_test(path):
        return kind, "test"
    if path.endswith((".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".css", ".html", ".vue")):
        return kind, "source"
    return kind, "other"


@dataclass
class _Summary:
    tools: Counter[str] = field(default_factory=Counter)
    selectors: Counter[str] = field(default_factory=Counter)
    sources: Counter[str] = field(default_factory=Counter)
    errors: Counter[str] = field(default_factory=Counter)
    gaps: Counter[str] = field(default_factory=Counter)
    truncated: int = 0
    empty: int = 0

    def record(self, root: Path, name: str, args: object, reply: dict[str, object]) -> None:
        body = decode_reply(name, reply)
        self.tools[name] += 1
        if body.error:
            self.errors[body.error] += 1
        self.empty += int(body.status == "empty")
        if body.truncated:
            self.truncated += 1
            if body.gaps:
                self.gaps.update(gap.reason for gap in body.gaps)
            else:
                self.gaps["unknown"] += 1
        if name == "search_code":
            return
        items = args.get("items") if isinstance(args, dict) else None
        limit = 7 if name == "inspect_code" else 8
        if not isinstance(items, list) or not 1 <= len(items) <= limit:
            items = [None]
        for item in items:
            kind, source = _classify_item(root, item)
            self.selectors[kind] += 1
            self.sources[source] += 1


class _Sample:
    def __init__(self) -> None:
        self._roles: defaultdict[str, _Summary] = defaultdict(_Summary)
        self._lock = Lock()

    def record(
        self,
        root: Path,
        role: Role,
        calls: list[tuple[str, object]],
        results: list[dict[str, object]],
    ) -> None:
        with self._lock:
            for (name, args), result in zip(calls, results, strict=True):
                if name in _TOOLS:
                    self._roles[role.value].record(root, name, args, result)

    def snapshot(self) -> dict[str, ReadRequests]:
        with self._lock:
            return {
                role: ReadRequests.model_validate(data, from_attributes=True)
                for role, data in self._roles.items()
            }


_current: ContextVar[_Sample | None] = ContextVar("swe_read_requests", default=None)


@contextmanager
def measure_read_requests() -> Iterator[_Sample]:
    sample = _Sample()
    token = _current.set(sample)
    try:
        yield sample
    finally:
        _current.reset(token)


def current_read_requests() -> _Sample | None:
    return _current.get()
