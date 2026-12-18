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


def _query_identity(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """仅用于已通过入口契约的参数，沙箱仍校验并执行原调用。"""
    if name == "search_files":
        # 按原文通过长度校验后再折叠大小写。折叠可能变长，不将折叠结果回传执行。
        value = arguments["pattern"]
        patterns = [value] if isinstance(value, str) else value
        folded = sorted({p.replace("\\", "/").casefold() for p in patterns})
        return {**arguments, "pattern": folded}
    # 配对检索中词和路径的位置共同决定范围，不能分别排序或去重。
    if arguments.get("paired") or name not in ("search_code", "inspect_code", "find_symbol"):
        return arguments

    identity = arguments.copy()
    query = arguments.get("query")
    if isinstance(query, list) and not arguments.get("symbol"):
        # 逐行查任一字面量，顺序不影响命中和截断。符号模式不接受数组。
        terms = sorted(set(query))
        identity["query"] = terms[0] if len(terms) == 1 else terms

    path = arguments.get("path", "")
    if isinstance(path, list):
        # 多个失败路径须按原顺序报告。find_symbol 对显式文件和数组的类型检查不同。
        paths = list(dict.fromkeys(p.replace("\\", "/") for p in path))
        if len(paths) == 1 and paths[0] and name != "find_symbol":
            identity["path"] = paths[0]
        else:
            identity["path"] = paths
    elif path:
        identity["path"] = path.replace("\\", "/")
    return identity


def query_key(root: Path, name: str, arguments: dict[str, Any]) -> bytes:
    identity = _query_identity(name, arguments)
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
