"""SWE 模型发起的搜读。按当前首包比对请求，归档仅保留计数。"""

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
_COVERAGE = {"full", "partial", "coordinate"}
_MAX = 2**53 - 1
type _Counts = dict[str, Annotated[int, Field(gt=0, le=_MAX)]]
type _Entry = tuple[str, int, int, str]


class SourceCoverage(BaseModel):
    """首包按定义计，后续按请求项计。两者不要求一一对应。"""

    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    initial: _Counts
    requests: _Counts

    @model_validator(mode="after")
    def check_counts(self) -> Self:
        if (
            not self.initial.keys() <= _COVERAGE
            or not 0 < sum(self.initial.values()) <= _MAX
            or not self.requests.keys() <= self.initial.keys() | {"overlap", "outside", "unknown"}
            or sum(self.requests.values()) > _MAX
        ):
            raise ValueError("首轮源码覆盖统计不一致")
        return self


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


def _classify_item(root: Path, item: object) -> tuple[str, str, str, str]:
    if not isinstance(item, str):
        return "unknown", "unknown", "", ""
    if item.startswith("@more-"):
        return "continuation", "unknown", "", ""
    try:
        path, marker, selector = source_tools._split_item(root, item)
    except ToolError:
        return "unknown", "unknown", "", ""
    if not marker:
        kind = "file"
    elif marker == "#":
        kind = "heading"
    else:
        kind = "lines" if source_tools._RANGE.fullmatch(selector) else "symbol"
    if path.endswith(".md"):
        source = "document"
    elif _is_test(path):
        source = "test"
    elif path.endswith((".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".css", ".html", ".vue")):
        source = "source"
    else:
        source = "other"
    return kind, source, path, selector


def _relation(entries: tuple[_Entry, ...], kind: str, path: str, selector: str) -> str:
    """只比较请求坐标。跨边界或同时命中父子定义均不推断为已完整提供。"""
    if not path:
        return "unknown"
    local = [entry for entry in entries if entry[0].partition(":")[0] == path]
    if not local:
        return "outside"
    if kind == "file":
        return "overlap"
    if kind == "symbol":
        target = path + ":" + selector.partition("@")[0]
        states = [entry[3] for entry in local if entry[0] == target]
        return states[0] if len(states) == 1 else "unknown"
    if kind != "lines":
        return "unknown"
    start, end = map(int, selector.split("-"))
    if not 1 <= start <= end:
        return "unknown"
    hits = [entry for entry in local if entry[1] <= end and entry[2] >= start]
    if len(hits) == 1 and hits[0][1] <= start and end <= hits[0][2]:
        return hits[0][3]
    return "overlap" if hits else "outside"


@dataclass
class _Summary:
    tools: Counter[str] = field(default_factory=Counter)
    selectors: Counter[str] = field(default_factory=Counter)
    sources: Counter[str] = field(default_factory=Counter)
    errors: Counter[str] = field(default_factory=Counter)
    gaps: Counter[str] = field(default_factory=Counter)
    truncated: int = 0
    empty: int = 0
    entries: tuple[_Entry, ...] = field(default=(), repr=False)
    initial: Counter[str] = field(default_factory=Counter)
    requests: Counter[str] = field(default_factory=Counter)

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
            kind, source, path, selector = _classify_item(root, item)
            self.selectors[kind] += 1
            self.sources[source] += 1
            if self.entries:
                relation = (
                    _relation(self.entries, kind, path, selector)
                    if body.status == "ok"
                    else "unknown"
                )
                self.requests[relation] += 1


class _Sample:
    def __init__(self, *, track_coverage: bool) -> None:
        self.track_coverage = track_coverage
        self._roles: defaultdict[str, _Summary] = defaultdict(_Summary)
        self._lock = Lock()

    def start_context(self, role: Role, entries: list[_Entry]) -> None:
        """同角色新调用一律替换旧坐标，空列表表示本次没有可核实的源码包。"""
        if not self.track_coverage:
            return
        with self._lock:
            data = self._roles[role.value]
            data.entries = tuple(entries)
            data.initial.update(entry[3] for entry in entries)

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
                if data.tools
            }

    def coverage(self) -> dict[str, SourceCoverage]:
        with self._lock:
            return {
                role: SourceCoverage.model_validate(data, from_attributes=True)
                for role, data in self._roles.items()
                if data.initial
            }


_current: ContextVar[_Sample | None] = ContextVar("swe_read_requests", default=None)


@contextmanager
def measure_read_requests(*, track_coverage: bool = False) -> Iterator[_Sample]:
    sample = _Sample(track_coverage=track_coverage)
    token = _current.set(sample)
    try:
        yield sample
    finally:
        _current.reset(token)


def current_read_requests() -> _Sample | None:
    return _current.get()
