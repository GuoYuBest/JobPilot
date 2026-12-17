"""沙箱内的固定 Git 与 Python 检查。调用者仅能选取受信源码或测试节点。"""

import os
import re
import shutil
import subprocess
from pathlib import Path
from time import monotonic, sleep

from .tool_scope import ToolError, list_sources, normalize_path, require_repository, require_source

_MAX_OUTPUT = 512 * 1024
_TEST = re.compile(r"tests/(?:[a-zA-Z_]\w*/)*test_\w+\.py(?:::[a-zA-Z_]\w*){0,2}", re.ASCII)
_SUMMARY = re.compile(r"\b\d+ (?:passed|failed|skipped|xfailed|xpassed|errors?|deselected)\b")
_LOCATION = re.compile(r"^([\w./\\-]+\.py:\d+(?::\d+)?): (.+)$")
_CODE = re.compile(r"^(?:[A-Z]+\d+|invalid-syntax)\b|\[[a-z-]+\]$")
_SCOPE = "仅检查现存、已跟踪且在允许范围内的源码与 HEAD 的差异。"


def _execute(root: Path, args: list[str], *, git: bool) -> tuple[int, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith(("GIT_", "PYTEST_", "MYPY_", "RUFF_"))
    }
    env.update(
        GIT_OPTIONAL_LOCKS="0",
        GIT_TERMINAL_PROMPT="0",
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
    )
    try:
        with subprocess.Popen(
            args,
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL if git else subprocess.STDOUT,
            bufsize=0,
        ) as child:
            try:
                assert child.stdout is not None
                os.set_blocking(child.stdout.fileno(), False)
                deadline = monotonic() + (15 if git else 90)
                output = bytearray()
                while True:
                    if monotonic() >= deadline:
                        raise ToolError("timeout")
                    code = child.poll()
                    chunk = child.stdout.read(16384)
                    if chunk:
                        output.extend(chunk)
                        if len(output) > _MAX_OUTPUT:
                            raise ToolError("output_limit")
                    elif code is not None:
                        return code, output.decode("utf-8", errors="replace")
                    else:
                        sleep(0.01)
            finally:
                if child.poll() is None:
                    child.kill()
    except OSError as exc:
        raise ToolError("unavailable") from exc


def _git(root: Path, *args: str, check: bool = False) -> str:
    require_repository(root)
    executable = shutil.which("git")
    if not executable or Path(executable).resolve().is_relative_to(root):
        raise ToolError("unavailable")
    # 保留受信主机的 autocrlf 与快照的 whitespace 规则，避免误报整份 CRLF 文件。
    command = [
        executable,
        "--git-dir",
        str(root / ".git"),
        "--work-tree",
        str(root),
        "--no-pager",
        "--literal-pathspecs",
        "-c",
        "core.fsmonitor=false",
        "-c",
        f"core.hooksPath={os.devnull}",
        "-c",
        "core.quotePath=false",
        *args,
    ]
    if sum(len(part) + 3 for part in command) > 30000:
        raise ToolError("output_limit")
    code, output = _execute(root, command, git=True)
    if code:
        # 仅返回出错行号，不回显 diff --check 中的原文。
        if check:
            locations = [
                line.rsplit(": ", 1)[0]
                for line in output.splitlines()
                if re.fullmatch(r"[\w./-]+:\d+: [a-z ,.-]+", line)
            ]
            if locations:
                raise ToolError("check_failed", "diff --check\n" + "\n".join(locations[:12]), code)
        raise ToolError("git_failed", exit_code=code)
    return output


def _changes(root: Path) -> list[str]:
    output = _git(
        root,
        "status",
        "--porcelain=v1",
        "-z",
        "--no-renames",
        "--untracked-files=all",
        "--ignore-submodules=all",
    )
    allowed = set(list_sources(root))
    return [row for row in output.split("\0") if row and row[3:] in allowed]


def git_status(root: Path) -> str:
    """仅列出允许范围内的现存文件，含未跟踪文件。"""
    return "\n".join(_changes(root))


def _diff(root: Path, path: str, *, check: bool) -> str:
    if path:
        path = normalize_path(root, path)
        require_source(root, path)
        if check:
            _git(root, "ls-files", "--error-unmatch", "--", path)
        names = [path]
    else:
        names = [row[3:] for row in _changes(root) if not row.startswith("??")]
    if not names:
        return f"范围内无改动，未执行 git diff --check。{_SCOPE}" if check else ""
    output = _git(
        root,
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "--no-color",
        "--ignore-submodules=all",
        "--check" if check else "--unified=2",
        "HEAD",
        "--",
        *names,
        check=check,
    )
    return f"git diff --check OK ({len(names)}). {_SCOPE}" if check else output


def git_diff(root: Path, path: str = "") -> str:
    """查看已跟踪源码的工作区及暂存区合并差异。"""
    return _diff(root, path, check=False)


def check_diff(root: Path, path: str = "") -> str:
    """核对空白与冲突标记。未跟踪文件不能作为已通过的检查。"""
    return _diff(root, path, check=True)


def _python(root: Path, *args: str) -> tuple[int, str]:
    bindir = root / ".venv" / ("Scripts" if os.name == "nt" else "bin")
    python = bindir / ("python.exe" if os.name == "nt" else "python")
    if (
        bindir.resolve() != bindir
        or not python.is_file()
        or (os.name == "nt" and python.resolve() != python)
    ):
        raise ToolError("unavailable")
    return _execute(root, [str(python), "-I", "-B", "-X", "utf8", "-m", *args], git=False)


def run_tests(root: Path, path: str) -> str:
    """只运行给定测试文件或其中的类、方法，不执行目录或自选命令。"""
    file, sep, node = path.partition("::")
    try:
        path = normalize_path(root, file) + sep + node
    except ToolError as exc:
        raise ToolError("invalid_test", exc.detail) from exc
    if not _TEST.fullmatch(path):
        raise ToolError("invalid_test")
    require_source(root, path.partition("::")[0])
    code, output = _python(
        root,
        "pytest",
        "-q",
        "-p",
        "no:cacheprovider",
        "--tb=line",
        "--color=no",
        "--override-ini=addopts=",
        "--",
        path,
    )
    lines = output.rstrip().splitlines()
    summary = ", ".join(_SUMMARY.findall(lines[-1])) if lines else ""
    if code or not re.search(r"\b[1-9]\d* passed\b", summary):
        failed = [
            m[1] for line in lines if (m := re.match(r"^(?:FAILED|ERROR) (tests/[\w./:]+)", line))
        ]
        raise ToolError("check_failed", "\n".join([summary, *failed[:10]]).strip(), code)
    return f"{path}: {summary}"


def _check_source(root: Path, path: str, *args: str) -> str:
    # 即使在 -- 之后，部分检查器也会把 @ 文件解释为参数清单。
    path = normalize_path(root, path)
    if not re.fullmatch(r"[\w][\w./-]*\.py", path):
        raise ToolError("invalid_path")
    require_source(root, path)
    code, output = _python(root, *args, "--", path)
    if code:
        locations = []
        for line in output.splitlines():
            if match := _LOCATION.fullmatch(line):
                error = _CODE.search(match[2])
                locations.append(match[1] + (" " + error[0] if error else ""))
        raise ToolError("check_failed", "\n".join(locations[:12]), code)
    return f"{args[0]} OK: {path}"


def run_lint(root: Path, path: str) -> str:
    """执行单文件只检查的 Ruff 命令。"""
    return _check_source(
        root, path, "ruff", "check", "--no-cache", "--no-fix", "--output-format=concise"
    )


def type_check(root: Path, path: str) -> str:
    """使用当前项目的 mypy 配置检查单文件。"""
    return _check_source(root, path, "mypy", "--no-incremental", f"--cache-dir={os.devnull}")
