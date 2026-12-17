"""工具只从宿主工作副本的 Git 清单选择文件，每次调用独立核对。"""

import os
import re
import shutil
import stat
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from core.file_snapshot import read_snapshot

_EXTENSIONS = frozenset(
    ".py .pyi .tsx .ts .js .jsx .css .html .md .toml .json .yaml .yml .txt .sql .vue".split()
)
_EXCLUDED = frozenset(
    "node_modules dist build output __pycache__ coverage venv credentials secrets private".split()
)
_PRIVATE = re.compile(
    r"(?:^|[_.-])(?:credentials?|secrets?|passwords?|tokens?|cookies?|auth|settings\.local)"
    r"(?:$|[_.-])",
    re.I,
)
PRIVATE_KEY = re.compile(r"-----(?:BEGIN|END) [A-Z0-9 ]*PRIVATE KEY-----", re.I)
_BLOCKED = {
    "backend/config/settings.json",
    "core/monitor/swe_checks.py",
    "core/monitor/swe_dataset.py",
    "core/monitor/swe_eval.py",
}
_catalog: ContextVar[dict[Path, dict[str, Path]] | None] = ContextVar("tool_catalog", default=None)


class ToolError(Exception):
    def __init__(self, code: str, detail: str = "", exit_code: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail
        self.exit_code = exit_code


@contextmanager
def source_scope() -> Iterator[None]:
    token = _catalog.set({})
    try:
        yield
    finally:
        _catalog.reset(token)


def require_repository(root: Path) -> None:
    git = root / ".git"
    if (
        not root.is_absolute()
        or root.resolve() != root
        or not git.is_dir()
        or git.is_symlink()
        or git.is_junction()
        or git.resolve() != git
        or any(
            os.environ.get(key)
            for key in (
                "GIT_DIR",
                "GIT_WORK_TREE",
                "GIT_INDEX_FILE",
                "GIT_COMMON_DIR",
                "GIT_OBJECT_DIRECTORY",
                "GIT_ALTERNATE_OBJECT_DIRECTORIES",
            )
        )
    ):
        raise ToolError("invalid_path")


def _allowed(name: str) -> bool:
    parts = name.casefold().split("/")
    return (
        0 < len(name) <= 400
        and name.isprintable()
        and not any(s in name for s in ("\\", ":"))
        and not any(
            not p or p.startswith(".") or p in _EXCLUDED or p.endswith((" ", ".")) for p in parts
        )
        and name.casefold() not in _BLOCKED
        and not any(_PRIVATE.search(p) for p in parts)
        and Path(name).suffix.lower() in _EXTENSIONS
        and (len(parts) == 1 or parts[0] in ("backend", "core", "frontend", "tests", "docs"))
    )


def _is_file(path: Path) -> bool:
    try:
        info = path.lstat()
        return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and path.resolve() == path
    except (FileNotFoundError, NotADirectoryError):
        return False


def _sources(root: Path) -> dict[str, Path]:
    cache = _catalog.get()
    if cache is not None and root in cache:
        return cache[root]
    require_repository(root)
    executable = shutil.which("git")
    if not executable or Path(executable).resolve().is_relative_to(root):
        raise ToolError("unavailable")
    try:
        raw = subprocess.run(
            [
                executable,
                "--git-dir",
                str(root / ".git"),
                "--work-tree",
                str(root),
                "-c",
                "core.fsmonitor=false",
                "ls-files",
                "-z",
                "--cached",
                "--others",
                "--exclude-standard",
            ],
            cwd=root,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=8,
            check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise ToolError("git_failed") from exc
    if len(raw) > 4 * 1024 * 1024 or raw.count(b"\0") > 10000:
        raise ToolError("scan_limit")
    sources = {
        name: root / name
        for name in raw.decode("utf-8").split("\0")
        if _allowed(name) and _is_file(root / name)
    }
    if cache is not None:
        cache[root] = sources
    return sources


def list_sources(root: Path) -> list[str]:
    return sorted(_sources(root))


def require_source(root: Path, path: str) -> Path:
    if not _allowed(path):
        raise ToolError("invalid_path")
    source = _sources(root).get(path)
    if source is None or not _is_file(source):
        raise ToolError("not_found")
    return source


def read_text(root: Path, path: str) -> str:
    source = require_source(root, path)
    if source.stat().st_size > 512 * 1024:
        raise ToolError("output_limit")
    text = read_snapshot(source, 512 * 1024).decode("utf-8-sig")
    if PRIVATE_KEY.search(text):
        raise ToolError("access_denied")
    if "\0" in text:
        raise ToolError("unsupported_file")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def check_path(root: Path, path: str) -> str:
    source = require_source(root, path)
    with source.open("rb") as stream:
        stream.read(1)
    return f"{path} readable bytes={source.stat().st_size}"
