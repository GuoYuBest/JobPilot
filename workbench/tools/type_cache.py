"""同次任务中复用 mypy 自有缓存。每次仍在独立验证沙箱调用 mypy。"""

import os
import re
import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from contextvars import ContextVar
from hashlib import sha256
from pathlib import Path
from threading import Lock
from uuid import uuid4

from .file_snapshot import read_snapshot


def _databases(directory: Path) -> Iterator[Path]:
    for path in sorted(directory.iterdir()):
        if path.name in {".gitignore", "CACHEDIR.TAG", "missing_stubs"}:
            read_snapshot(path, 512 * 1024)
            continue
        if not re.fullmatch(r"3\.\d+", path.name) or path.resolve() != path:
            raise OSError("缓存版本目录无效")
        for db in sorted(path.iterdir()):
            if not re.fullmatch(r"cache(?:\.\d+)?\.db", db.name):
                raise OSError("缓存分片无效")
            yield db


def _fingerprint(directory: Path) -> bytes | None:
    """只对本任务生成的缓存做完整性检查。宿主不打开沙箱数据库。"""
    digest = sha256()
    total = 0
    try:
        if directory.resolve() != directory:
            return None
        for name in ("pyproject.toml", "mypy.ini", ".mypy.ini", "setup.cfg", "uv.lock"):
            config = directory.parent.parent / name
            if config.exists():
                digest.update(name.encode())
                digest.update(sha256(read_snapshot(config, 8 * 1024**2)).digest())
        for db in _databases(directory):
            raw = read_snapshot(db, 64 * 1024**2)
            total += len(raw)
            if total > 512 * 1024**2:
                return None
            digest.update(str(db).encode())
            digest.update(sha256(raw).digest())
        return digest.digest() if total else None
    except OSError:
        return None


class TypeCache:
    """绑定一个工作区和随机子目录。失败、意外写入或换工作区时禁用复用。"""

    def __init__(self) -> None:
        self._directory: Path | None = None
        self._identity: os.stat_result | None = None
        self._stamp: bytes | None = None
        self._lock = Lock()

    @contextmanager
    def use(self, root: Path) -> Iterator[str | None]:
        with self._lock:
            directory = self._directory
            if directory is None:
                directory = root / ".mypy_cache" / uuid4().hex
                try:
                    if directory.resolve() != directory:
                        raise OSError("缓存路径无效")
                    directory.mkdir(parents=True)
                except OSError:
                    yield None
                    return
                self._directory = directory
                self._identity = directory.stat()
            elif (
                root != directory.parent.parent
                or not self._stamp
                or self._stamp != _fingerprint(directory)
            ):
                yield None
                return
            self._stamp = None
            yield directory.name

    def confirm(self) -> None:
        """仅在 use 持锁期间、宿主核准本次成功回执后调用。"""
        if self._directory:
            self._stamp = _fingerprint(self._directory)

    def close(self) -> None:
        with self._lock:
            if self._directory:
                if (
                    self._directory.resolve() != self._directory
                    or not self._identity
                    or not os.path.samestat(self._directory.stat(), self._identity)
                ):
                    raise OSError("缓存路径已更换")
                shutil.rmtree(self._directory)
                self._directory = None
                self._identity = None
                self._stamp = None


_active: ContextVar[str | None] = ContextVar("type_cache_id", default=None)


@contextmanager
def select_cache(identifier: str | None) -> Iterator[None]:
    token = _active.set(identifier)
    try:
        yield
    finally:
        _active.reset(token)


def _sources_match(root: Path, directory: Path) -> bool:
    """mypy 以秒判断 mtime。复用前在沙箱额外比对已缓存输入的内容，防止同秒等长改动。"""
    from librt.internal import cache_version
    from mypy.cache import CACHE_VERSION, CacheMeta, ReadBuffer
    from mypy.util import hash_digest

    header = bytes([cache_version(), CACHE_VERSION])
    for db in _databases(directory):
        if db.resolve() != db or not db.is_file() or db.stat().st_nlink != 1:
            return False
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
            for (raw,) in conn.execute("SELECT data FROM files2 WHERE path LIKE '%.meta.%'"):
                if not isinstance(raw, bytes) or not raw.startswith(header):
                    return False
                meta = CacheMeta.read(ReadBuffer(raw[2:]), "")
                if not meta:
                    return False
                path = root / meta.path
                if not path.is_relative_to(root) or path.resolve() != path:
                    return False
                if path.is_dir() and not meta.hash:
                    continue
                if (
                    path.suffix not in {".py", ".pyi"}
                    or not path.is_file()
                    or path.stat().st_size != meta.size
                    or meta.size > 32 * 1024**2
                ):
                    return False
                if hash_digest(path.read_bytes()) != meta.hash:
                    return False
    return True


def cache_options(root: Path) -> tuple[str, ...]:
    """无会话、格式不匹配或依赖不可确认时直接走原全量检查。"""
    identifier = _active.get()
    if identifier and re.fullmatch("[a-f0-9]{32}", identifier):
        directory = root / ".mypy_cache" / identifier
        try:
            if directory.resolve() == directory and _sources_match(root, directory):
                return "--incremental", "--sqlite-cache", f"--cache-dir={directory}"
        except (ImportError, OSError, sqlite3.Error, ValueError):
            pass
    return "--no-incremental", f"--cache-dir={os.devnull}"
