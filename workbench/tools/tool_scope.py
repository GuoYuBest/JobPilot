"""仅从宿主工作副本的 Git 清单选择文件。批内共享清单，读取前再验文件身份。"""

import os
import re
import shutil
import stat
import subprocess
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path, PureWindowsPath

from packaging.utils import canonicalize_name
from packaging.version import Version

from workbench.config.source_paths import EVALUATION_SOURCES, WORKBENCH_MODULES
from workbench.tools.file_snapshot import read_snapshot

from .tool_cache import observe_text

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
SECRET_LINE = re.compile(
    r"(?i)(?:\b[\w-]*?(?:password|passwd|access_token|refresh_token|api[_-]?key|authorization|secret)"
    r"['\"]?\s*[:=]|bearer\s+|sk-[A-Za-z0-9_-]{12})"
)
_BLOCKED = {
    "tests/test_swe_hidden.py",
    "backend/config/settings.json",
    # 历史 SWE 副本仍保留重构前的目录。
    "core/monitor/swe_checks.py",
    "core/monitor/swe_dataset.py",
    "core/monitor/swe_eval.py",
}
_MODULES = {"backend", "core", "frontend", "tests", "docs", "workbench"}
_PATH_HINT = "请用仓库相对路径，不含上级跳转、隐藏目录、受限文件或设备名。"
_FILE_HINT = "此处须指定单个源码或文档文件，目录或通配符请使用搜索工具。"
_GLOB = re.compile(r"[*?[]")


@dataclass(frozen=True)
class _SourceCatalog:
    files: dict[str, Path]
    excluded: set[str]
    has_tracked_lock: bool
    tracked: frozenset[str]
    untracked: frozenset[str]


_catalog: ContextVar[dict[Path, _SourceCatalog] | None] = ContextVar("tool_catalog", default=None)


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


def _allowed_module(parts: list[str], pattern: bool) -> bool:
    if len(parts) == 1 or (pattern and _GLOB.search(parts[0])):
        return True
    if parts[0] in {"core", "workbench"} and parts[1] == "monitor":
        return not (
            parts[-1].endswith(".json")
            and (parts[-1].startswith("code-") or parts[-1].endswith("-questions.json"))
        )
    if parts[0] != "workbench":
        return parts[0] in _MODULES
    if parts[1] == "evaluation":
        return len(parts) == 2 or (
            len(parts) == 3
            and (parts[2] in EVALUATION_SOURCES or bool(pattern and _GLOB.search(parts[2])))
        )
    return (
        parts[1] in WORKBENCH_MODULES
        or (len(parts) == 2 and parts[1] in {"readme.md", "architecture.md", "__init__.py"})
        or bool(pattern and _GLOB.search(parts[1]))
    )


def _allowed(name: str, *, pattern: bool = False) -> bool:
    parts = name.casefold().split("/")
    return (
        0 < len(name) <= 400
        and name.isprintable()
        and not any(s in name for s in '\\:<>"|')
        and (pattern or not _GLOB.search(name))
        and not any(
            not p
            or p.startswith(".")
            or p in _EXCLUDED
            or p.endswith((" ", "."))
            or PureWindowsPath(p).is_reserved()
            for p in parts
        )
        and name.casefold() not in _BLOCKED
        and not any(_PRIVATE.search(p) for p in parts)
        and (pattern or Path(name).suffix.lower() in _EXTENSIONS)
        and _allowed_module(parts, pattern)
    )


def normalize_path(root: Path, path: str) -> str:
    """纯词法转换，绝对路径只能相对当前宿主根目录。结果仍须匹配受信清单。"""
    name = path.replace("\\", "/")
    if not name.strip() or name.startswith("//") or ".." in name.split("/"):
        raise ToolError("invalid_path", _PATH_HINT)
    candidate = Path(name)
    if candidate.is_absolute():
        try:
            candidate = candidate.relative_to(root)
        except ValueError:
            raise ToolError("invalid_path", _PATH_HINT) from None
    elif candidate.anchor:
        raise ToolError("invalid_path", _PATH_HINT)
    name = candidate.as_posix()
    if name != "." and not _allowed(name, pattern=True):
        raise ToolError("invalid_path", _PATH_HINT)
    return name


def _is_file(path: Path) -> bool:
    try:
        info = path.lstat()
        return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and path.resolve() == path
    except (FileNotFoundError, NotADirectoryError):
        return False


def _sources(root: Path) -> _SourceCatalog:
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
                "-t",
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
    except subprocess.TimeoutExpired as exc:
        raise ToolError("timeout") from exc
    except OSError as exc:
        raise ToolError("unavailable") from exc
    except subprocess.SubprocessError as exc:
        raise ToolError("git_failed") from exc
    count = raw.count(b"\0")
    if len(raw) - 2 * count > 4 * 1024 * 1024 or count > 10000:
        raise ToolError("scan_limit")
    # -t 为每项增加两个字节。仅 H 表示普通已跟踪项，排除未跟踪、冲突及稀疏项。
    entries = set(raw.decode("utf-8").split("\0")) - {""}
    names = {entry[2:] for entry in entries}
    files = {name: root / name for name in names if _allowed(name) and _is_file(root / name)}
    tracked = frozenset(name for name in files if f"H {name}" in entries)
    untracked = frozenset(name for name in files if f"? {name}" in entries)
    sources = _SourceCatalog(
        files, names - files.keys(), "H uv.lock" in entries, tracked, untracked
    )
    if cache is not None:
        cache[root] = sources
    return sources


def list_sources(root: Path, *, tracked_only: bool = False) -> list[str]:
    catalog = _sources(root)
    return sorted(catalog.tracked if tracked_only else catalog.files)


def initial_test_paths(root: Path) -> frozenset[str] | None:
    """开发前仅登记名称。忽略规则可能变化，已有文件一律排除，清单不可靠时禁用新增预读。"""
    catalog = (_catalog.get() or {}).get(root)
    if catalog is None:
        return None
    existing = {
        name.casefold()
        for name in catalog.files.keys() | catalog.excluded
        if name.casefold().startswith("tests/")
    }
    directory = root / "tests"
    try:
        try:
            info = directory.lstat()
        except FileNotFoundError:
            return frozenset(existing)
        if (
            not stat.S_ISDIR(info.st_mode)
            or directory.is_junction()
            or directory.resolve() != directory
        ):
            return None
        with os.scandir(directory) as entries:
            for index, entry in enumerate(entries):
                if index >= 10000:
                    return None
                existing.add("tests/" + entry.name.casefold())
        if not os.path.samestat(info, directory.lstat()):
            return None
    except OSError:
        return None
    return frozenset(existing)


def untracked_sources(root: Path) -> frozenset[str]:
    """仅返回 Git 明确标记为未跟踪且已通过工具清单检查的文件。"""
    return _sources(root).untracked


def _summarize_versions(raw: bytes) -> str:
    packages = tomllib.loads(raw.decode("utf-8")).get("package")
    if not isinstance(packages, list) or not packages:
        raise ValueError
    lines: dict[str, None] = {}
    for package in packages:
        if not isinstance(package, dict):
            raise ValueError
        name, version = package.get("name"), package.get("version")
        if not isinstance(name, str) or not isinstance(version, str):
            raise ValueError
        project = canonicalize_name(name, validate=True)
        release = Version(version)
        lines[f'name = "{project}" version = "{release}"'] = None
    return "\n".join(lines)


def read_locked_versions(root: Path) -> str:
    """限根目录已跟踪的 uv.lock，仅返回包名和版本，原文不进入源码清单或缓存。"""
    catalog = _sources(root)
    path = root / "uv.lock"
    if "uv.lock" not in catalog.excluded:
        raise ToolError("not_found")
    if not catalog.has_tracked_lock or not _is_file(path):
        raise ToolError("access_denied")
    try:
        raw = read_snapshot(path, 2 * 1024 * 1024)
    except OSError:
        raise ToolError("read_failed") from None
    try:
        summary = _summarize_versions(raw)
    except (ValueError, RecursionError):
        raise ToolError("parse_failed") from None
    observe_text("uv.lock", summary)
    return summary


def _probe_directory(root: Path, name: str) -> bool:
    """未匹配时仅辨别缺失、空目录和拒绝。不得跟随链接或直接打开未授权文件。"""
    current = root
    for part in Path(name).parts:
        with os.scandir(current) as entries:
            entry = next((item for item in entries if item.name == part), None)
            if entry is None:
                return False
            current = Path(entry.path)
            if (
                (current.parent == root and part.casefold() not in _MODULES)
                or not entry.is_dir(follow_symlinks=False)
                or current.is_junction()
                or current.resolve() != current
            ):
                raise ToolError("access_denied", _PATH_HINT)
    return True


def matches_glob(path: str, pattern: str) -> bool:
    """按路径段匹配，只有独立的 ** 能匹配零层或多层目录。"""
    parts = path.split("/")
    positions = {0}
    for segment in pattern.split("/"):
        if segment == "**":
            positions = set(range(min(positions), len(parts) + 1))
        else:
            positions = {
                i + 1 for i in positions if i < len(parts) and fnmatchcase(parts[i], segment)
            }
        if not positions:
            return False
    return len(parts) in positions


def resolve_paths(root: Path, path: str) -> list[str]:
    """目录递归筛选，glob 仅匹配清单中的相对路径，不交给 shell 或文件系统展开。"""
    name = normalize_path(root, path)
    catalog = _sources(root)
    files = catalog.files
    if name in files:
        if not _is_file(files[name]):
            raise ToolError("access_denied", _PATH_HINT)
        return [name]
    if name == ".":
        return sorted(files)
    if match := _GLOB.search(name):
        prefix = name[: match.start()].rpartition("/")[0]
        if prefix and not _probe_directory(root, prefix):
            return []
        selected = sorted(f for f in files if matches_glob(f, name))
        if not selected and any(matches_glob(f, name) for f in catalog.excluded):
            raise ToolError("access_denied", _PATH_HINT)
        return selected
    selected = sorted(f for f in files if f.startswith(name + "/"))
    if not selected:
        _probe_directory(root, name)
    return selected


def require_source(root: Path, path: str) -> Path:
    name = normalize_path(root, path)
    if not _allowed(name):
        raise ToolError("invalid_path", _FILE_HINT)
    source = _sources(root).files.get(name)
    if source is None or not _is_file(source):
        raise ToolError("not_found", "文件不在可读清单内，请先用 search_files 核对相对文件名。")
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
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    observe_text(source.relative_to(root).as_posix(), text)
    return text


def check_path(root: Path, path: str) -> str:
    name = normalize_path(root, path)
    files = _sources(root).files
    if name in files:
        source = require_source(root, name)
        with source.open("rb") as stream:
            stream.read(1)
        return f"{name} readable bytes={source.stat().st_size}"
    if _GLOB.search(name):
        matches = resolve_paths(root, name)
        return f"matched files={len(matches)}" if matches else ""
    if not _probe_directory(root, name):
        return ""
    count = sum(name == "." or f.startswith(name + "/") for f in files)
    return f"{name} directory files={count}"
