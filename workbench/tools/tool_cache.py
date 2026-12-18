"""一次调度内复用只读结果，沙箱按当前清单与实际读取内容复核。"""

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from threading import Lock
from typing import Any

type Entry = tuple[dict[str, Any], dict[str, object]]
type Selector = tuple[str, str, str]


@dataclass(frozen=True)
class Part:
    manifest: str
    position: int
    digest: str
    selector: Selector
    text: str


class ReadSet(dict[str, str]):
    lengths: list[int] | None = None


class Cache(dict[bytes, Entry]):
    def __init__(self) -> None:
        super().__init__()
        self.lock = Lock()
        self.batches: dict[bytes, tuple[Path, list[Part]]] = {}
        self.hits = 0
        self.total = 0


_cache: ContextVar[Cache | None] = ContextVar("jobpilot_read_results", default=None)
_reads: ContextVar[ReadSet | None] = ContextVar("jobpilot_file_hashes", default=None)


@contextmanager
def tool_session() -> Iterator[None]:
    """外层持有脱敏结果。只向下一次只读沙箱发指纹，绝不传上个角色的原文。"""
    entries = Cache()
    token = _cache.set(entries)
    try:
        yield
    finally:
        entries.batches.clear()
        entries.clear()
        _cache.reset(token)


def current_cache() -> Cache | None:
    return _cache.get()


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


def index_batch(
    selectors: list[Selector], texts: list[str], stamp: dict[str, Any], digests: list[str]
) -> list[Part]:
    # list_sources 按规范相对路径排序。只用本次请求的路径，不接收沙箱指定的路径。
    names = sorted({name for name, _, _ in selectors})
    if len(names) != len(digests):
        return []
    files = {k: (i, d) for k, i, d in zip(names, stamp["positions"], digests, strict=True)}
    return [
        Part(stamp["manifest"], *files[item[0]], item, text)
        for item, text in zip(selectors, texts, strict=True)
    ]


def batch_candidate(
    cache: Cache, root: Path, selectors: list[Selector]
) -> tuple[dict[str, Any], list[Part]] | None:
    """只组合相同清单、每个文件同一版本的片段。沙箱仅复核本次所选文件。"""
    names = {name for name, _, _ in selectors}
    files: dict[str, tuple[int, str]] = {}
    parts: list[Part] = []
    with cache.lock:
        for folder, batch in reversed(cache.batches.values()):
            if folder != root:
                continue
            for part in batch:
                name = part.selector[0]
                if name not in names or (parts and parts[0].manifest != part.manifest):
                    continue
                version = (part.position, part.digest)
                if files.setdefault(name, version) == version:
                    parts.append(part)
    if files.keys() != names:
        return None
    versions = sorted(files.values())
    return {
        "manifest": parts[0].manifest,
        "positions": [i for i, _ in versions],
        "content": content_digest([d for _, d in versions]),
    }, parts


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
        "manifest": sha256("\0".join(files).encode()).hexdigest(),
        "positions": positions,
        "content": content_digest([reads[files[i]] for i in positions]),
    }


def unchanged(
    stamp: dict[str, Any],
    files: list[str],
    read: Callable[[str], str],
    *,
    selected: set[str] | None = None,
) -> bool:
    if stamp["manifest"] != sha256("\0".join(files).encode()).hexdigest():
        return False
    positions = stamp["positions"]
    if len(positions) > 1024 or any(
        type(i) is not int or not 0 <= i < len(files) for i in positions
    ):
        return False
    if selected is not None and {files[i] for i in positions} != selected:
        return False
    with record_reads() as reads:
        for i in positions:
            read(files[i])
        return stamp == make_stamp(files, reads)
