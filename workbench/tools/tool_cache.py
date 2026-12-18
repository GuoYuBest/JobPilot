"""一次调度内复用只读结果，沙箱按当前清单与实际读取内容复核。"""

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
from pathlib import Path
from threading import Lock
from typing import Any

type Entry = tuple[dict[str, Any], dict[str, object]]


class Cache(dict[bytes, Entry]):
    def __init__(self) -> None:
        super().__init__()
        self.lock = Lock()
        self.hits = 0
        self.total = 0


_cache: ContextVar[Cache | None] = ContextVar("jobpilot_read_results", default=None)
_reads: ContextVar[dict[str, str] | None] = ContextVar("jobpilot_file_hashes", default=None)


@contextmanager
def tool_session() -> Iterator[None]:
    """外层持有脱敏结果。只向下一次只读沙箱发指纹，绝不传上个角色的原文。"""
    entries = Cache()
    token = _cache.set(entries)
    try:
        yield
    finally:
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
def record_reads() -> Iterator[dict[str, str]]:
    reads: dict[str, str] = {}
    token = _reads.set(reads)
    try:
        yield reads
    finally:
        _reads.reset(token)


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
        "content": sha256("".join(reads[files[i]] for i in positions).encode()).hexdigest(),
    }


def unchanged(stamp: dict[str, Any], files: list[str], read: Callable[[str], str]) -> bool:
    if stamp["manifest"] != sha256("\0".join(files).encode()).hexdigest():
        return False
    positions = stamp["positions"]
    if len(positions) > 1024 or any(
        type(i) is not int or not 0 <= i < len(files) for i in positions
    ):
        return False
    with record_reads() as reads:
        for i in positions:
            read(files[i])
        return stamp == make_stamp(files, reads)
