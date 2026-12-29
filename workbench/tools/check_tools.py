"""沙箱内的固定 Git 与 Python 检查。调用者仅能选取受信源码或测试节点。"""

import os
import re
import shutil
import subprocess
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from time import monotonic, sleep

from workbench.retrieval.code_index import parse_symbols

from .tool_reply import TRUNCATION_MARKER
from .tool_scope import (
    PRIVATE_KEY,
    ToolError,
    list_sources,
    normalize_path,
    read_text,
    redact_source,
    require_repository,
    require_source,
)
from .type_cache import cache_options

_MAX_OUTPUT = 512 * 1024
DEFAULT_PYTHON_CHECK_TIMEOUT_SECONDS = 90
_TEST = re.compile(r"tests/(?:[a-zA-Z_]\w*/)*test_\w+\.py(?:::[a-zA-Z_]\w*){0,2}", re.ASCII)
_SUMMARY = re.compile(r"\b\d+ (?:passed|failed|skipped|xfailed|xpassed|errors?|deselected)\b")
_LOCATION = re.compile(r"^([\w./\\-]+\.py:\d+(?::\d+)?): (.+)$")
_CODE = re.compile(r"^(?:[A-Z]+\d+|invalid-syntax)\b|\[[a-z-]+\]$")
_SCOPE = "仅检查现存、已跟踪且在允许范围内的源码与 HEAD 的差异。"
_NO_DIFF = f"范围内无改动，未执行 git diff --check。{_SCOPE}"
_CHECK_LABELS = ("预检及 check_diff", "run_lint", "type_check", "run_tests")
_MAX_LOCATIONS = 12
_DIFF_PAGE_CHARS = 3800
_DIFF_MAX_CHARS = 64_000
_DIFF_DIGEST = re.compile(r"[0-9a-f]{64}")
_DIFF_PAGE_HEADER = re.compile(r"\[git_diff_page ([0-9a-f]{64}) (\d{1,5}) (\d{1,5}) (\d{1,5})\]")
_DIFF_HUNK = re.compile(r"(?m)^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@")


class CheckStreamError(ToolError):
    """检查已启动，但读取结果流时中断。"""


@dataclass(frozen=True, slots=True, repr=False)
class DiffPage:
    digest: str
    start: int
    end: int
    total: int
    text: str


def parse_diff_page(text: str) -> DiffPage | None:
    """识别沙箱发出的单文件差异页，按半开字符区间核对长度。"""
    header, separator, payload = text.partition("\n")
    match = _DIFF_PAGE_HEADER.fullmatch(header)
    if not separator or match is None:
        return None
    start, end, total = (int(match[i]) for i in (2, 3, 4))
    if not (
        0 <= start < end <= total <= _DIFF_MAX_CHARS
        and end - start == len(payload) <= _DIFF_PAGE_CHARS
    ):
        return None
    return DiffPage(match[1], start, end, total, payload)


def _execute(
    root: Path, args: list[str], *, git: bool, timeout_seconds: float | None = None
) -> tuple[int, str]:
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
    if Path(args[0]).stem.lower() == "node":
        env = {key: value for key, value in env.items() if not key.upper().startswith("NODE_")}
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
                deadline = monotonic() + (
                    timeout_seconds
                    if timeout_seconds is not None
                    else (15 if git else DEFAULT_PYTHON_CHECK_TIMEOUT_SECONDS)
                )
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
            except OSError as exc:
                raise CheckStreamError("unavailable") from exc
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


_change_sets: ContextVar[dict[Path, list[str]] | None] = ContextVar(
    "jobpilot_git_changes", default=None
)


@contextmanager
def share_changes() -> Iterator[None]:
    """同一只读批次内共享已核实的改动清单，离开批次即失效。"""
    token = _change_sets.set({})
    try:
        yield
    finally:
        _change_sets.reset(token)


def _changes(root: Path) -> list[str]:
    changes = _change_sets.get()
    if changes is not None and root in changes:
        return changes[root]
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
    rows = [row for row in output.split("\0") if row and row[3:] in allowed]
    if changes is not None:
        changes[root] = rows
    return rows


def git_status(root: Path) -> str:
    """仅列出允许范围内的现存文件，含未跟踪文件。"""
    return "\n".join(_changes(root))


def _diff(root: Path, path: str, *, check: bool, changes: list[str] | None = None) -> str:
    if path:
        path = normalize_path(root, path)
        require_source(root, path)
        if check:
            _git(root, "ls-files", "--error-unmatch", "--", path)
        names = [path]
    else:
        if changes is None:
            changes = _changes(root)
        names = [row[3:] for row in changes if not row.startswith("??")]
    if not names:
        return _NO_DIFF if check else ""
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


def _limit_lines(text: str, budget: int) -> str:
    if len(text) <= budget:
        return text
    # 保留整行供外层凭据过滤，避免在匹配标记中间截断。
    marker = "… [truncated]"
    end = text.rfind("\n", 0, budget - len(marker)) + 1
    return text[:end] + marker


def _git_diff_page(root: Path, path: str, start: int, expected_digest: str) -> str:
    if (
        type(start) is not int
        or not 0 <= start < _DIFF_MAX_CHARS
        or (not expected_digest and start != 0)
        or (expected_digest and not _DIFF_DIGEST.fullmatch(expected_digest))
    ):
        raise ToolError("invalid_arguments", "续读须使用上一页的结束位置和整份差异摘要。")
    if not path or normalize_path(root, path) != path or any(char.isspace() for char in path):
        raise ToolError("invalid_path", "分页须指定规范的单个仓库相对文件路径。")
    require_source(root, path)
    _git(root, "ls-files", "--error-unmatch", "--", path)
    diff = _diff(root, path, check=False)
    if len(diff) > _DIFF_MAX_CHARS:
        raise ToolError("output_limit", "当前文件差异超过完整分页上限。")
    if not diff:
        if expected_digest:
            raise ToolError("invalid_arguments", "差异已变化，请重新核对清单和第一页。")
        return ""
    if "[redacted]" in diff or redact_source(diff) != diff:
        raise ToolError("access_denied", "差异内容无法完整、安全地分页。")
    if (
        not diff.startswith(f"diff --git a/{path} b/{path}\n")
        or "\ndiff --git " in diff
        or not diff.endswith("\n")
        or "\ufffd" in diff
        or not _DIFF_HUNK.search(diff)
    ):
        raise ToolError("unsupported_file", "分页仅支持可核对的单文件文本差异。")
    digest = sha256(diff.encode()).hexdigest()
    if expected_digest and expected_digest != digest:
        raise ToolError("invalid_arguments", "差异已变化，请重新核对清单和第一页。")
    if start >= len(diff):
        raise ToolError("out_of_range", "分页起点超出当前差异范围。")
    end = min(start + _DIFF_PAGE_CHARS, len(diff))
    if diff[end - 1] != "\n" and TRUNCATION_MARKER.match(diff[end:]):
        end -= 1
    return f"[git_diff_page {digest} {start} {end} {len(diff)}]\n" + diff[start:end]


def git_diff(
    root: Path,
    path: str = "",
    include_status: bool = False,
    *,
    page_start: int | None = None,
    page_digest: str = "",
) -> str:
    """可附全局可见状态。path 只限定已跟踪源码的差异范围。"""
    if page_start is not None:
        if include_status:
            raise ToolError("invalid_arguments", "分页时不能附带全局变更清单。")
        return _git_diff_page(root, path, page_start, page_digest)
    if page_digest:
        raise ToolError("invalid_arguments", "差异摘要仅用于分页。")
    if not include_status:
        return _diff(root, path, check=False)
    changes = _changes(root)
    status = "\n".join(changes)
    diff = _diff(root, path, check=False, changes=changes)
    if not status and not diff:
        return ""
    if PRIVATE_KEY.search(status) or PRIVATE_KEY.search(diff):
        return "[redacted]"
    header, divider = "[git_status]\n", "\n[git_diff]\n"
    budget = 4000 - len(header) - len(divider)
    status = _limit_lines(status, max(budget // 2, budget - len(diff)))
    return header + status + divider + _limit_lines(diff, budget - len(status))


def check_diff(root: Path, path: str = "") -> str:
    """核对空白与冲突标记。未跟踪文件不能作为已通过的检查。"""
    return _diff(root, path, check=True)


_python_check_timeout: ContextVar[int | None] = ContextVar("python_check_timeout", default=None)


@contextmanager
def use_host_python_check_timeout(timeout_seconds: int | None) -> Iterator[None]:
    """仅用于已核验检查信箱，普通角色工具仍使用原有入参和默认预算。"""
    token = _python_check_timeout.set(timeout_seconds)
    try:
        yield
    finally:
        _python_check_timeout.reset(token)


def _python(root: Path, *args: str) -> tuple[int, str]:
    bindir = root / ".venv" / ("Scripts" if os.name == "nt" else "bin")
    python = bindir / ("python.exe" if os.name == "nt" else "python")
    if (
        bindir.resolve() != bindir
        or not python.is_file()
        or (os.name == "nt" and python.resolve() != python)
    ):
        raise ToolError("unavailable")
    command = [str(python), "-I", "-B", "-X", "utf8", "-m", *args]
    timeout_seconds = _python_check_timeout.get()
    if timeout_seconds is not None:
        return _execute(root, command, git=False, timeout_seconds=timeout_seconds)
    return _execute(root, command, git=False)


def is_test_target(path: str) -> bool:
    """只检查宿主指定的相对路径和节点语法，文件范围在沙箱内另行校验。"""
    return len(path) <= 512 and _TEST.fullmatch(path) is not None


def normalize_test_target(root: Path, path: str) -> str:
    """纯词法校验，用于对照沙箱返回的规范目标。不可据此访问文件。"""
    file, sep, node = path.partition("::")
    try:
        path = normalize_path(root, file) + sep + node
    except ToolError as exc:
        raise ToolError("invalid_test", exc.detail) from exc
    if not is_test_target(path):
        raise ToolError("invalid_test")
    return path


def iter_check_targets(root: Path, path: str | list[str], *, is_test: bool) -> Iterator[str]:
    """仅做词法核对并保序去重。沙箱仍须核实文件清单。"""
    paths = [path] if isinstance(path, str) else path
    if not isinstance(paths, list) or not 1 <= len(paths) <= 8:
        raise ToolError("invalid_arguments")
    seen: set[str] = set()
    for item in paths:
        if not isinstance(item, str) or len(item) > 512:
            raise ToolError("invalid_arguments")
        if is_test:
            target = normalize_test_target(root, item)
        else:
            # 即使在 -- 之后，部分检查器也会把 @ 文件解释为参数清单。
            target = normalize_path(root, item)
            if not re.fullmatch(r"[\w][\w./-]*\.py", target):
                raise ToolError("invalid_path")
        if target not in seen:
            seen.add(target)
            yield target


def _resolve_targets(root: Path, path: str | list[str], *, is_test: bool) -> list[str]:
    targets = []
    for target in iter_check_targets(root, path, is_test=is_test):
        require_source(root, target.partition("::")[0])
        targets.append(target)
    return targets


def _check_passed_targets(lines: list[str], targets: list[str], summary: str) -> None:
    # 仅核对 pytest 末尾的 -rp 摘要，单个目标全跳过时不能借其他目标通过。
    count = re.search(r"\b([1-9]\d{0,5}) passed\b", summary)
    end = len(lines) - 1
    # pytest 在短摘要之后仍可能打印收尾警告，警告正文不作为通过证据。
    for index in range(end - 1, -1, -1):
        if re.fullmatch(r"=+ short test summary info =+", lines[index]):
            break
        if re.fullmatch(r"=+ warnings summary(?: \(final\))? =+", lines[index]):
            end = index
    start = end - int(count[1]) if count else 0
    if (
        start < 1
        or not re.fullmatch(r"=+ short test summary info =+", lines[start - 1])
        or not all(line.startswith("PASSED ") for line in lines[start:end])
    ):
        raise ToolError("check_failed", "无法核实各测试目标的通过记录。", 0)
    passed = [line.removeprefix("PASSED ").replace("\\", "/") for line in lines[start:end]]
    for target in targets:
        prefixes = (target + "::", target + "[")
        if not any(node == target or node.startswith(prefixes) for node in passed):
            raise ToolError("check_failed", f"{target}: 无通过记录。{summary}", 0)


_CASE_ERRORS = {
    "AssertionError",
    "ValueError",
    "KeyError",
    "TypeError",
    "IndexError",
    "AttributeError",
    "ValidationError",
    "ZeroDivisionError",
}
_ENV_ERRORS = {
    "PermissionError",
    "FileNotFoundError",
    "ModuleNotFoundError",
    "ImportError",
    "TimeoutError",
    "OSError",
    "ConnectionError",
    "MemoryError",
}
_SQLITE_HINTS = {
    "sqlite3.OperationalError",
    "sqlite3.IntegrityError",
    "sqlite3.ProgrammingError",
    "sqlite3.DatabaseError",
}
_BATCH_HINT = "本批未定位回溯类别（不归因到用例）"
_OPERATOR = r"(?:==|!=|<=|>=|<|>|is not|is|not in|in)"
_CONSTANT = r"(?:None|False|True)"
_ASSERTION = re.compile(rf"(?:{_CONSTANT} {_OPERATOR} {_CONSTANT}|{_OPERATOR} 未成立)")


def _diagnose_error(message: str) -> str:
    """只输出固定类型、失败的比较关系以及布尔值或空值，不返回表达式和异常正文。"""
    name = message.partition(":")[0]
    if message.startswith(("assert ", "AssertionError: assert ")):
        expression = message.removeprefix("AssertionError: ").removeprefix("assert ")
        if _ASSERTION.fullmatch(expression):
            return "AssertionError " + expression
        if match := re.fullmatch(
            rf"(?:-?\d+|{_CONSTANT}) ({_OPERATOR}) (?:-?\d+|{_CONSTANT})", expression
        ):
            return f"AssertionError {match[1]} 未成立"
        return "AssertionError"
    return name if name in _CASE_ERRORS | _ENV_ERRORS else "未定位"


def _matches_report(message: str, report: str) -> bool:
    return (
        not report
        or message == report
        or (report.endswith("...") and message.startswith(report[:-3]))
    )


def _failure_category(message: str, report: str, *, is_single: bool) -> str:
    """多项失败时，短摘要也必须能独立核对提示类别。只输出固定类别。"""
    if not _matches_report(message, report):
        return ""
    name, sep, _ = message.partition(":")
    if sep and name in _SQLITE_HINTS and (is_single or report.startswith(name + ":")):
        return name
    prefix = "Failed: DID NOT RAISE "
    if message.startswith(prefix) and (is_single or report.startswith(prefix)):
        return "未抛出预期异常"
    category = _diagnose_error(message).partition(" ")[0]
    if category != "未定位" and (
        is_single or category == _diagnose_error(report).partition(" ")[0]
    ):
        return category
    return ""


def _verified_frames(
    trace: list[str], locations: list[tuple[int, re.Match[str]]], reports: list[str]
) -> set[int]:
    """逐项核对 E 行、缩进的断言解释、回溯及对应短摘要，不向外传递原文。"""
    begin = 0
    verified = set()
    for i, (offset, location) in enumerate(locations, 1):
        if (
            begin < offset
            and trace[begin] == "E   " + location[3]
            and all(row.startswith("    ") for row in trace[begin + 1 : offset])
            and _matches_report(location[3], reports[i - 1])
        ):
            verified.add(i)
        begin = offset + 1
    return verified


def _batch_category(message: str) -> str:
    """仅汇总固定类型，不使用环境错误、参数值、比较关系或错误正文。"""
    if message.startswith("pydantic_core._pydantic_core.ValidationError:"):
        return "ValidationError"
    category = _failure_category(message, "", is_single=True)
    return category if category in _CASE_ERRORS or category in _SQLITE_HINTS else ""


def _failure_detail(root: Path, targets: list[str], lines: list[str], summary: str) -> str:
    # pytest 的短摘要会按终端宽度裁剪。出错行只取本次目标函数内的回溯帧。
    summaries = [
        i for i, line in enumerate(lines) if re.fullmatch(r"=+ short test summary info =+", line)
    ]
    if len(summaries) != 1:
        return summary
    start = summaries[0]
    nodes = []
    reports = []
    parameters: dict[str, set[str]] = {}
    ambiguous = set()
    for row in lines[start + 1 : -1]:
        match = re.fullmatch(r"(FAILED|ERROR) (tests/[\w./:]+)(\[.*?\])?(?: - (.*))?", row)
        if not match:
            continue
        node = match[2]
        if not is_test_target(node) or not any(
            node == t or node.startswith(t + "::") for t in targets
        ):
            continue
        if match[1] != "FAILED" or node in nodes and not (match[3] and node in parameters):
            ambiguous.add(node)
        if suffix := match[3]:
            seen = parameters.setdefault(node, set())
            if suffix in seen or "] - " in (match[4] or ""):
                ambiguous.add(node)
            seen.add(suffix)
        nodes.append(node)
        reports.append(match[4] or "")
        if len(nodes) > 10:
            return _limit_lines("\n".join([summary, *nodes[:10], "… [truncated]"]), 4000)
    if not nodes:
        return summary
    sections = [i for i, line in enumerate(lines[:start]) if re.fullmatch(r"=+ FAILURES =+", line)]
    trace = lines[sections[0] + 1 : start] if len(sections) == 1 else []
    for i, row in enumerate(trace):
        if re.fullmatch(r"=+ .+ =+|_+ Captured .+ _+", row):
            trace = trace[:i]
            break
    errors = {row[4:] for row in trace if row.startswith("E   ")}
    # pytest 的行级回溯与 FAILED 摘要均按失败记录顺序输出。相互调用的
    # 两个测试可以各有唯一帧，但帧的来源恰好相反，故还须核对总数与次序。
    locations = [
        (offset, location)
        for offset, row in enumerate(trace)
        if (location := re.fullmatch(r"(.+\.py):([1-9]\d{0,6}): (.+)", row))
    ]
    failure_count = sum(row.startswith("FAILED ") for row in lines[start + 1 : -1])
    is_complete = (
        len(locations) == len(nodes) == failure_count
        and summary.partition(",")[0] == f"{failure_count} failed"
    )
    verified = _verified_frames(trace, locations, reports) if is_complete else set()
    frames: dict[str, dict[int, tuple[int, str]]] = {}
    entries = {}
    # 未索引的测试文件无法排除另一个用例，不能为核查汇总追加读取。
    test_positions = {
        i
        for i, (_, location) in enumerate(locations, 1)
        if Path(location[1].replace("\\", "/")).name.startswith("test_")
    }
    for path in {node.partition("::")[0] for node in nodes}:
        try:
            symbols = parse_symbols(path, read_text(root, path))
        except (OSError, ToolError, SyntaxError, ValueError, RecursionError):
            continue
        local = {}
        for node in nodes:
            file, _, case = node.partition("::")
            if symbol := symbols.get(file + ":" + case.replace("::", ".")):
                local[node] = symbol
                entries[node] = symbol.start
        for position, (_, location) in enumerate(locations, 1):
            if root / location[1].replace("\\", "/") != root / path:
                continue
            number = int(location[2])
            owners = [
                key.partition(":")[2].split(".")[-1]
                for key, symbol in symbols.items()
                if symbol.start <= number <= symbol.end
            ]
            if owners and not any(name.startswith("test") for name in owners):
                test_positions.discard(position)
            for node, symbol in local.items():
                if symbol.start <= number <= symbol.end:
                    frames.setdefault(node, {})[position] = number, location[3]
                    test_positions.add(position)
    # 参数 ID 不进入回执。整组的每一帧都须属于同一测试，且不能借用其他用例的帧。
    for node in parameters:
        positions = {i for i, name in enumerate(nodes, 1) if name == node}
        if not positions <= verified or frames.get(node, {}).keys() != positions:
            ambiguous.add(node)
    can_count = len(verified) == len(nodes) and locations[-1][0] + 1 == len(trace)
    counts: Counter[str] = Counter()
    details = []
    for index, node in enumerate(nodes, 1):
        matches = frames.get(node, {})
        if node in ambiguous or node not in parameters and len(matches) > 1:
            details.append(f"[{index}] ? 未定位")
        elif index not in matches or not is_complete:
            hint = ""
            if errors and node in entries:
                entry = f"排查入口 L{entries[node]}，非出错行"
                if can_count and not matches and index not in test_positions:
                    message = locations[index - 1][1][3]
                    if category := _batch_category(message):
                        counts[category] += 1
                    elif (
                        targets == nodes == [node]
                        and node not in parameters
                        and summary == "1 failed"
                        and start + 3 == len(lines)
                        and not message.endswith("...")
                    ):
                        category = _failure_category(message, reports[index - 1], is_single=False)
                        if category in _ENV_ERRORS:
                            entry += f"，环境异常 {category}"
                hint = f"（{entry}）"
            details.append(f"[{index}] ? 未定位{hint}")
        else:
            number, message = matches[index]
            category = _failure_category(message, reports[index - 1], is_single=len(nodes) == 1)
            if node in parameters:
                hint = f"参数化排查 L{number}" + (f" {category}" if category else "")
                details.append(f"[{index}] ? 未定位（{hint}）")
                continue
            diagnosis = _diagnose_error(message)
            if message in errors and diagnosis == "未定位" and category:
                diagnosis += f"（排查提示 {category}）"
            details.append(f"[{index}] L{number} {diagnosis}")
    result = "\n".join([summary, *nodes, *details])
    if counts:
        extra = (
            "\n" + _BATCH_HINT + " " + "、".join(f"{k} × {v}" for k, v in sorted(counts.items()))
        )
        if len(result) + len(extra) <= 4000:
            return result + extra
    return _limit_lines(result, 4000)


def split_test_failure(text: str) -> tuple[list[str], bool]:
    """校验失败摘要之后的行。无诊断不能抵扣，环境异常或无法确认的诊断不能据以返修。"""
    rows = text.split("\n")
    start = next((i for i, row in enumerate(rows) if row.startswith("[")), len(rows))
    nodes, details = rows[:start], rows[start:]
    if not 1 <= len(nodes) <= 10 or not all(
        "::" in node and is_test_target(node) for node in nodes
    ):
        raise ValueError
    if not details:
        return nodes, False
    if len(nodes) != len(set(nodes)):
        raise ValueError
    only_assertions = True
    for index, row in enumerate(details, 1):
        match = re.fullmatch(rf"\[{index}\] L[1-9][0-9]{{0,6}} ([A-Za-z]+)(?: (.+))?", row)
        if not match or match[1] not in _CASE_ERRORS:
            raise ValueError
        if match[2] and (match[1] != "AssertionError" or not _ASSERTION.fullmatch(match[2])):
            raise ValueError
        only_assertions &= match[1] == "AssertionError"
    if len(details) != len(nodes):
        raise ValueError
    return nodes, only_assertions


def run_tests(root: Path, path: str | list[str]) -> str:
    """一次运行指定测试文件或其中的类、方法，不执行目录或自选命令。"""
    targets = _resolve_targets(root, path, is_test=True)
    should_check_targets = len(targets) > 1 or "::" in targets[0]
    # 锁定的 pytest 以父选择器收集重叠目标。仍须逐个核实原始目标。
    code, output = _python(
        root,
        "pytest",
        "-q",
        "-p",
        "no:cacheprovider",
        "--tb=line",
        "--show-capture=no",
        "--color=no",
        "--override-ini=addopts=",
        *(["-rfEp"] if should_check_targets else []),
        "--",
        *targets,
    )
    lines = output.rstrip().splitlines()
    summary = ", ".join(_SUMMARY.findall(lines[-1])) if lines else ""
    if code or not re.search(r"\b[1-9]\d* passed\b", summary):
        raise ToolError("check_failed", _failure_detail(root, targets, lines, summary), code)
    if should_check_targets:
        _check_passed_targets(lines, targets, summary)
    return f"{', '.join(targets)}: {summary}"


def _check_source(root: Path, path: str | list[str], *args: str) -> str:
    targets = _resolve_targets(root, path, is_test=False)
    if args[0] == "mypy":
        args = (*args, *cache_options(root))
    code, output = _python(root, *args, "--", *targets)
    if code:
        locations = []
        for line in output.splitlines():
            if match := _LOCATION.fullmatch(line):
                error = _CODE.search(match[2])
                locations.append(match[1] + (" " + error[0] if error else ""))
        raise ToolError("check_failed", "\n".join(locations[:_MAX_LOCATIONS]), code)
    return f"{args[0]} OK: {', '.join(targets)}"


def run_lint(root: Path, path: str | list[str]) -> str:
    """一次对指定文件执行只检查的 Ruff 命令。"""
    return _check_source(
        root,
        path,
        "ruff",
        "check",
        "--no-cache",
        "--no-fix",
        "--output-format=concise",
    )


def type_check(root: Path, path: str | list[str]) -> str:
    """使用当前项目的 mypy 配置一次检查指定文件。"""
    return _check_source(root, path, "mypy")


def verify_python(root: Path, path: str | list[str], tests: str | list[str]) -> str:
    """组合验证的只读首步。所有目标均须合法，后续检查由宿主逐项隔离执行。"""
    _resolve_targets(root, path, is_test=False)
    _resolve_targets(root, tests, is_test=True)
    return check_diff(root)


def split_python_checks(
    path: str | list[str], tests: str | list[str]
) -> list[tuple[str, dict[str, str | list[str]]]]:
    """仅生成固定计划。每步在自己的沙箱内重新核实所用路径。"""
    return [
        (verify_python.__name__, {"path": path, "tests": tests}),
        (run_lint.__name__, {"path": path}),
        (type_check.__name__, {"path": path}),
        (run_tests.__name__, {"path": tests}),
    ]


def _check_summary(completed: list[str]) -> str:
    count = len(completed)
    if count > len(_CHECK_LABELS) or any(not text.strip() for text in completed):
        raise ToolError("internal_error")
    lines = []
    for index, name in enumerate(_CHECK_LABELS):
        if index < count:
            text = completed[index]
            # 目标已在请求中给出，去除重复的路径清单，保留检查范围及 pytest 摘要。
            if index in (1, 2):
                text = text.partition(": ")[0]
            elif index == 3:
                text = text.rpartition(": ")[2]
            status = "完成 " + _limit_lines(text, 200)
        elif index == count:
            status = "失败"
        else:
            status = "未执行"
        lines.append(f"[{name}] {status}")
    return "\n".join(lines)


def format_python_checks(completed: list[str], failure: ToolError | None = None) -> str:
    """合并按序核实的脱敏回执。先列状态，再为首个错误保留诊断空间。"""
    if (len(completed) == len(_CHECK_LABELS)) != (failure is None):
        raise ToolError("internal_error")
    summary = _check_summary(completed)
    if failure is not None:
        if failure.detail:
            budget = 4000 - len(summary) - 1
            detail = failure.detail
            if len(detail) > budget and len(completed) == len(_CHECK_LABELS) - 1:
                detail = detail.partition("\n" + _BATCH_HINT)[0]
            summary += "\n" + _limit_lines(detail, budget)
        raise ToolError(failure.code, summary, failure.exit_code) from failure
    return summary


def has_diff_receipt(text: str) -> bool:
    """复验要求有宿主生成的完整预检结果，包括仅有未跟踪文件的情形。"""
    label = f"[{_CHECK_LABELS[0]}] 完成 "
    if not text.startswith(label):
        return False
    first = text.partition("\n")[0].removeprefix(label)
    return first == _NO_DIFF or bool(
        re.fullmatch(r"git diff --check OK \([1-9][0-9]*\)\. " + re.escape(_SCOPE), first)
    )


def source_failure_paths(root: Path, text: str) -> set[str]:
    """从组合验证首个静态检查失败中核对诊断位置，不接受环境错误或 pytest 摘要。"""
    statuses = len(_CHECK_LABELS)
    lines = text.split("\n")
    if not has_diff_receipt(text) or not 1 <= len(lines) - statuses <= _MAX_LOCATIONS:
        return set()
    first = lines[0].removeprefix(f"[{_CHECK_LABELS[0]}] 完成 ")
    summary = "\n".join(lines[:statuses])
    if summary == _check_summary([first]):
        code = r"(?:[A-Z]+[0-9]+|invalid-syntax)"
    elif summary == _check_summary([first, "ruff OK"]):
        code = r"\[[a-z-]+\]"
    else:
        return set()
    paths = set()
    for line in lines[statuses:]:
        match = re.fullmatch(r"([\w./\\-]+\.py):[1-9]\d*(?::[1-9]\d*)?(?: " + code + ")?", line)
        if not match:
            return set()
        paths.add(normalize_path(root, match[1]))
    return paths
