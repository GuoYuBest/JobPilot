"""一次调度内复用只读结果，沙箱按当前清单与实际读取内容复核。"""

import json
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from threading import Lock
from typing import Any, Literal, Self

from langchain_core.messages.utils import count_tokens_approximately
from pydantic import BaseModel, ConfigDict, NonNegativeInt, model_validator

from . import read_worker
from .type_cache import TypeCache

type Entry = tuple[dict[str, Any], dict[str, object]]
type Selector = tuple[str, str, str]
_EMPTY_TOKENS = count_tokens_approximately([""])


@dataclass(frozen=True)
class Part:
    digest: str
    selector: Selector
    text: str


class _Counters(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)

    def delta(self, before: Self | None) -> Self | None:
        if before is None or before == self:
            return None
        return type(self).model_validate(
            {key: value - getattr(before, key) for key, value in self.model_dump().items()}
        )


class ToolTimings(_Counters):
    """实际启动的只读批次、验证步骤次数及宿主等待时间，包含失败。"""

    read_batches: NonNegativeInt = 0
    read_ms: NonNegativeInt = 0
    preflight_calls: NonNegativeInt = 0
    preflight_ms: NonNegativeInt = 0
    lint_calls: NonNegativeInt = 0
    lint_ms: NonNegativeInt = 0
    typecheck_calls: NonNegativeInt = 0
    typecheck_ms: NonNegativeInt = 0
    tests_calls: NonNegativeInt = 0
    tests_ms: NonNegativeInt = 0

    @model_validator(mode="after")
    def check_counts(self) -> Self:
        for step in ("read", "preflight", "lint", "typecheck", "tests"):
            calls = "read_batches" if step == "read" else f"{step}_calls"
            if getattr(self, f"{step}_ms") and not getattr(self, calls):
                raise ValueError("未执行步骤不得记录耗时")
        return self


class FileReuse(_Counters):
    """单个沙箱请求按路径计数。文件对象、选择段、检索和解析可以重叠。"""

    file_reuses: NonNegativeInt = 0
    section_reuses: NonNegativeInt = 0
    search_reuses: NonNegativeInt = 0
    ast_reuses: NonNegativeInt = 0
    manifest_changes: NonNegativeInt = 0


class ReadStats(FileReuse):
    """前六种请求结果互斥，全命中仍按完整工具回执统计。"""

    full: NonNegativeInt = 0
    partial: NonNegativeInt = 0
    cold: NonNegativeInt = 0
    changed: NonNegativeInt = 0
    uncovered: NonNegativeInt = 0
    failed: NonNegativeInt = 0


class ReadQuality(_Counters):
    """三种搜读工具成功返回的次数。重复项也可能被截断或为空。"""

    observed: NonNegativeInt
    truncated: NonNegativeInt
    repeated: NonNegativeInt
    complete: NonNegativeInt

    @model_validator(mode="after")
    def check_totals(self) -> Self:
        if self.repeated > self.observed or self.complete + self.truncated > self.observed:
            raise ValueError("搜读质量计数不一致")
        return self


class ReadOverlap(_Counters):
    """SWE 中可核实的行区间读取总行数、重合行数及其中跨角色重合行数。"""

    lines: NonNegativeInt = 0
    overlap: NonNegativeInt = 0
    cross_role: NonNegativeInt = 0

    @model_validator(mode="after")
    def check_totals(self) -> Self:
        if not self.cross_role <= self.overlap <= self.lines:
            raise ValueError("读取区间重合计数不一致")
        return self


type ReadRange = tuple[bytes, range]


class _OverlapSample:
    def __init__(self) -> None:
        self._lock = Lock()
        self._seen: dict[tuple[bytes, int], set[str]] = {}
        self._ranges: dict[tuple[bytes, str], list[ReadRange]] = {}
        self._lines = self._overlap = self._cross_role = 0

    def record(
        self, key: bytes, content: str, ranges: list[ReadRange] | None, role: str | None, count: int
    ) -> None:
        with self._lock:
            # 原回执对象直接命中时，只复用同一查询、同一内容指纹已核实的区间。
            if ranges is None:
                ranges = self._ranges.get((key, content), [])
            else:
                self._ranges[key, content] = ranges
            for version, numbers in ranges:
                for number in numbers:
                    line = version, number
                    self._lines += count
                    self._overlap += count if line in self._seen else count - 1
                    roles = self._seen.setdefault(line, set())
                    if role is not None:
                        if roles - {role}:
                            self._cross_role += count
                        roles.add(role)

    def snapshot(self) -> ReadOverlap:
        with self._lock:
            return ReadOverlap(
                lines=self._lines, overlap=self._overlap, cross_role=self._cross_role
            )


_overlap: ContextVar[_OverlapSample | None] = ContextVar("swe_read_overlap", default=None)


@contextmanager
def measure_overlap() -> Iterator[_OverlapSample]:
    """仅在本轮评测内保留文件版本摘要与已核对行号。"""
    sample = _OverlapSample()
    token = _overlap.set(sample)
    try:
        yield sample
    finally:
        _overlap.reset(token)


def current_overlap() -> _OverlapSample | None:
    return _overlap.get()


class ReadRecovery(_Counters):
    """按段记截断原因，按请求记录成功续读、未补齐的区间和回执规模。"""

    file: NonNegativeInt
    batch: NonNegativeInt
    search: NonNegativeInt
    line: NonNegativeInt
    original_chars: NonNegativeInt
    returned_chars: NonNegativeInt
    body_chars: NonNegativeInt
    repeated_chars: NonNegativeInt
    continuations: NonNegativeInt
    continued: NonNegativeInt
    retruncated: NonNegativeInt
    continuation_chars: NonNegativeInt
    estimated_tokens: NonNegativeInt
    opened: NonNegativeInt
    closed: NonNegativeInt

    @model_validator(mode="after")
    def check_totals(self) -> Self:
        if (
            self.closed > self.opened
            or not self.retruncated <= self.continued <= self.continuations
            or self.closed > self.continued
            or (not self.continued and (self.estimated_tokens or self.continuation_chars))
            or max(self.repeated_chars, self.continuation_chars) > self.body_chars
            or self.returned_chars > self.original_chars
        ):
            raise ValueError("截断与续读统计不一致")
        return self


class ReadObservation(FileReuse):
    changed: bool = False
    # 沙箱内用于核实 section_reuses 的子集。旧文件对象本身没有复用。
    retained_ranges: NonNegativeInt = 0

    @model_validator(mode="after")
    def check_limits(self) -> Self:
        if (
            self.manifest_changes > 1
            or self.file_reuses > 10000
            or self.retained_ranges > min(self.section_reuses, 8)
            or (self.retained_ranges and not self.changed)
            or max(self.section_reuses - self.retained_ranges, self.search_reuses, self.ast_reuses)
            > self.file_reuses
        ):
            raise ValueError("只读复用计数不一致")
        return self


class ReadSet(dict[str, str]):
    lengths: list[int] | None = None

    def __init__(self) -> None:
        super().__init__()
        self.token = object()
        self.sources: dict[str, str] = {}
        self.reused: set[tuple[str, str]] = set()

    def observation(self, *, manifest_changed: bool) -> ReadObservation:
        kinds = Counter(kind for _, kind in self.reused)
        return ReadObservation(
            file_reuses=sum(state == "same" for state in self.sources.values()),
            section_reuses=kinds["section"],
            retained_ranges=sum(
                kind == "section" and self.sources[path] == "changed" for path, kind in self.reused
            ),
            search_reuses=kinds["search"],
            ast_reuses=kinds["ast"],
            changed="changed" in self.sources.values(),
            manifest_changes=int(manifest_changed),
        )


class Cache(dict[bytes, Entry]):
    def __init__(self) -> None:
        super().__init__()
        self.lock = Lock()
        self.type_cache = TypeCache()
        self.batches: dict[bytes, tuple[Path, list[Part]]] = {}
        self.pages: dict[bytes, list[dict[str, Any]]] = {}
        self.hits = 0
        self.total = 0
        self.stats: Counter[str] = Counter()
        self.timings: Counter[str] = Counter()
        self.quality = Counter(observed=0, truncated=0, repeated=0, complete=0)
        self.seen_queries: set[bytes] = set()
        self.recovery = Counter(dict.fromkeys(ReadRecovery.model_fields, 0))
        self.seen_bodies: set[tuple[bytes, bytes]] = set()

    def record_quality(
        self,
        key: bytes,
        count: int,
        *,
        empty: bool,
        truncated: bool,
        text: str,
        continuation: bool = False,
    ) -> None:
        """持锁记录已核验的成功回执。按会话内的归一化查询摘要计重复，独立于命中。"""
        self.quality["observed"] += count
        self.quality["repeated"] += count if key in self.seen_queries else count - 1
        self.seen_queries.add(key)
        if truncated:
            self.quality["truncated"] += count
        elif not empty:
            self.quality["complete"] += count
        if text:
            # 相同查询可能读到不同版本，只有正文也相同时才累加重复字符。
            identity = (key, sha256(text.encode()).digest())
            self.recovery["body_chars"] += len(text) * count
            repeats = count if identity in self.seen_bodies else count - 1
            self.recovery["repeated_chars"] += len(text) * repeats
            self.seen_bodies.add(identity)
            if continuation:
                estimate = count_tokens_approximately([text]) - _EMPTY_TOKENS
                self.recovery["estimated_tokens"] += count * estimate

    def record_recovery(
        self,
        count: int,
        *,
        reasons: tuple[str, ...] = (),
        original_chars: int = 0,
        returned_chars: int = 0,
        continuation: bool = False,
        success: bool = True,
        truncated: bool = False,
        continuation_chars: int = 0,
        opened: int = 0,
        closed: int = 0,
    ) -> None:
        """持锁按原调用次数计回执，同一批共用的区间只按实际发放和完成次数计。"""
        if continuation:
            self.recovery["continuations"] += count
        if not success:
            return
        if continuation:
            self.recovery["continued"] += count
            self.recovery["retruncated"] += count * int(truncated)
            self.recovery["continuation_chars"] += continuation_chars * count
        for reason in reasons:
            self.recovery[reason] += count
        self.recovery["original_chars"] += original_chars * count
        self.recovery["returned_chars"] += returned_chars * count
        self.recovery["opened"] += opened
        self.recovery["closed"] += closed

    def remember(self, key: bytes, stamp: dict[str, Any], reply: dict[str, object]) -> None:
        """持锁保存最新核准结果。达到容量后按写入顺序逐出旧结果及对应的片段。"""
        if key in self:
            del self[key]
            self.batches.pop(key, None)
            self.pages.pop(key, None)
        elif len(self) >= 64:
            oldest = next(iter(self))
            del self[oldest]
            self.batches.pop(oldest, None)
            self.pages.pop(oldest, None)
        self[key] = (stamp, reply)

    def record(self, item: dict[str, Any], count: int, had_candidate: bool) -> None:
        """持锁写入。合并批次中只有首次真正执行，重复项沿用完整结果。"""
        self.total += count
        if item.get("reused") is True:
            self.hits += count
            self.stats["full"] += count
            return
        if not item["reply"]["success"]:
            self.stats["failed"] += count
            return
        self.hits += count - 1
        self.stats["full"] += count - 1
        info = ReadObservation.model_validate(item.get("observation", {}))
        self.stats.update(info.model_dump(exclude={"changed", "retained_ranges"}))
        if info.section_reuses or info.search_reuses:
            self.stats["partial"] += 1
        elif info.changed or had_candidate:
            self.stats["changed"] += 1
        elif info.file_reuses:
            self.stats["uncovered"] += 1
        else:
            self.stats["cold"] += 1


_cache: ContextVar[Cache | None] = ContextVar("jobpilot_read_results", default=None)
_reads: ContextVar[ReadSet | None] = ContextVar("jobpilot_file_hashes", default=None)


@contextmanager
def tool_session() -> Iterator[None]:
    """外层持有脱敏结果。只向下一次只读沙箱发指纹，绝不传上个角色的原文。"""
    entries = Cache()
    token = _cache.set(entries)
    try:
        with read_worker.worker_session():
            yield
    finally:
        entries.seen_queries.clear()
        entries.seen_bodies.clear()
        entries.batches.clear()
        entries.pages.clear()
        entries.clear()
        _cache.reset(token)
        entries.type_cache.close()


def current_cache() -> Cache | None:
    return _cache.get()


def tool_timings() -> ToolTimings | None:
    entries = current_cache()
    if entries is None:
        return None
    with entries.lock:
        return ToolTimings.model_validate(dict(entries.timings))


def record_timing(name: str, elapsed_ms: float) -> None:
    entries = current_cache()
    if entries is None:
        return
    step = {
        "verify_python": "preflight",
        "run_lint": "lint",
        "type_check": "typecheck",
        "run_tests": "tests",
        "read": "read",
    }[name]
    with entries.lock:
        entries.timings["read_batches" if step == "read" else f"{step}_calls"] += 1
        entries.timings[f"{step}_ms"] += round(elapsed_ms)


def read_stats() -> ReadStats | None:
    entries = current_cache()
    if entries is None:
        return None
    with entries.lock:
        return ReadStats.model_validate(dict(entries.stats))


def read_quality() -> ReadQuality | None:
    entries = current_cache()
    if entries is None:
        return None
    with entries.lock:
        return ReadQuality.model_validate(dict(entries.quality))


def read_recovery() -> ReadRecovery | None:
    entries = current_cache()
    if entries is None:
        return None
    with entries.lock:
        return ReadRecovery.model_validate(dict(entries.recovery))


def current_read_token() -> object | None:
    reads = _reads.get()
    return reads.token if reads is not None else None


def observe_source(path: str, state: Literal["cold", "same", "changed"]) -> None:
    if (reads := _reads.get()) is not None:
        reads.sources.setdefault(path, state)


def observe_reuse(path: str, kind: Literal["section", "search", "ast"]) -> None:
    if (reads := _reads.get()) is None:
        return
    state = reads.sources.get(path)
    if state == "same" or (state == "changed" and kind == "section"):
        reads.reused.add((path, kind))


def read_counts() -> tuple[int, int] | None:
    """本次调度累计的成功复用数及有效只读搜读请求数，未启用计量时返回 None。"""
    entries = current_cache()
    if entries is None:
        return None
    with entries.lock:
        return entries.hits, entries.total


def query_key(root: Path, name: str, identity: dict[str, Any]) -> bytes:
    return sha256(json.dumps([str(root), name, identity], sort_keys=True).encode()).digest()


@contextmanager
def record_reads() -> Iterator[ReadSet]:
    reads = ReadSet()
    token = _reads.set(reads)
    try:
        yield reads
    finally:
        _reads.reset(token)


def observe_batch(lengths: list[int]) -> None:
    if (reads := _reads.get()) is not None:
        reads.lengths = lengths


def content_digest(digests: list[str]) -> str:
    return sha256("".join(digests).encode()).hexdigest()


def manifest_digest(files: list[str]) -> str:
    return sha256("\0".join(files).encode()).hexdigest()


def index_batch(selectors: list[Selector], texts: list[str], digests: list[str]) -> list[Part]:
    # 只用本次请求的路径，不接收沙箱指定的路径。
    names = sorted({name for name, _, _ in selectors})
    if len(names) != len(digests):
        return []
    files = dict(zip(names, digests, strict=True))
    return [Part(files[item[0]], item, text) for item, text in zip(selectors, texts, strict=True)]


def batch_candidate(
    cache: Cache, root: Path, selectors: list[Selector]
) -> tuple[dict[str, Any], list[Part]] | None:
    """只组合每个文件同一版本的片段。沙箱重新核准每个请求路径和文件内容。"""
    names = {name for name, _, _ in selectors}
    files: dict[str, str] = {}
    parts: list[Part] = []
    with cache.lock:
        for folder, batch in reversed(cache.batches.values()):
            if folder != root:
                continue
            for part in batch:
                name = part.selector[0]
                if name not in names:
                    continue
                if files.setdefault(name, part.digest) == part.digest:
                    parts.append(part)
    if files.keys() != names:
        return None
    stamp = make_stamp(sorted(files), files)
    return (stamp, parts) if stamp else None


def observe_text(path: str, text: str) -> None:
    reads = _reads.get()
    if reads is not None:
        digest = sha256(text.encode()).hexdigest()
        if reads.setdefault(path, digest) != digest:
            reads[path] = ""


def make_stamp(files: list[str], reads: dict[str, str]) -> dict[str, Any] | None:
    """以清单下标标识文件，不允许上次沙箱的输出指定这次要读的路径。"""
    if len(reads) > 1024 or not all(reads.values()):
        return None
    positions = [i for i, p in enumerate(files) if p in reads]
    if len(positions) != len(reads):
        return None
    return {
        "manifest": manifest_digest(files),
        "positions": positions,
        "content": content_digest([reads[files[i]] for i in positions]),
    }


def unchanged(
    stamp: dict[str, Any], files: list[str], read: Callable[[str], str], *, selected: set[str]
) -> bool:
    if stamp["manifest"] != manifest_digest(files):
        return False
    positions = stamp["positions"]
    if len(positions) > 1024 or any(
        type(i) is not int or not 0 <= i < len(files) for i in positions
    ):
        return False
    # 搜索可提前截断，但必须复核全部点名读取的文件，含组合搜读中的 items。
    if selected and not selected.issubset(files[i] for i in positions):
        return False
    with record_reads() as reads:
        for i in positions:
            read(files[i])
        return stamp == make_stamp(files, reads)
