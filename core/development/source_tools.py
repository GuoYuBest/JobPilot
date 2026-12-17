"""角色沙箱中的只读工具。所有路径均通过宿主清单和快照边界核验。"""

import re
from collections.abc import Iterator
from fnmatch import fnmatchcase
from pathlib import Path

from ..roles.code_index import Symbol, parse_symbols
from .tool_scope import ToolError, list_sources, read_text

_MAX_FILES = 1024
_MAX_CHARS = 16 * 1024 * 1024
_MAX_MATCH_CHARS = 128 * 1024
_FENCE = re.compile(r"^ {0,3}(\x60{3,}|~{3,})(.*)")
_HEADING = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*)|$)")


def _validate_term(term: str) -> None:
    if not term.strip() or any(ch in term for ch in "\r\n\0"):
        raise ToolError("invalid_arguments")


def _scan(root: Path, paths: list[str]) -> Iterator[tuple[str, str]]:
    if len(paths) > _MAX_FILES:
        raise ToolError("scan_limit")
    remaining = _MAX_CHARS
    for path in paths:
        source = read_text(root, path)
        remaining -= len(source)
        if remaining < 0:
            raise ToolError("scan_limit")
        yield path, source


def _collect_matches(entries: Iterator[str]) -> str:
    # 先限制行号及路径重复带来的膨胀，外层仍会按统一返回预算标记截断。
    rows = []
    remaining = _MAX_MATCH_CHARS
    for entry in entries:
        if len(entry) > remaining:
            rows.append(entry[: max(0, remaining)] + "\n… [truncated]")
            break
        rows.append(entry)
        remaining -= len(entry) + 1
    return "\n".join(rows)


def search_files(root: Path, pattern: str) -> str:
    """按仓库相对路径子串或通配符匹配，绝不将 pattern 用作文件系统路径。"""
    _validate_term(pattern)
    pattern = pattern.replace("\\", "/").casefold()
    return _collect_matches(
        name
        for name in list_sources(root)
        if pattern in name.casefold() or fnmatchcase(name.casefold(), pattern)
    )


def search_code(root: Path, query: str, path: str = "") -> str:
    """区分大小写的单行字面搜索。"""
    _validate_term(query)
    paths = [path] if path else list_sources(root)
    return _collect_matches(
        f"{name}:{number}: {line}"
        for name, text in _scan(root, paths)
        for number, line in enumerate(text.split("\n"), 1)
        if query in line
    )


def read_file(root: Path, path: str) -> str:
    return read_text(root, path)


def _number(lines: list[str], start: int) -> str:
    return "\n".join(f"{i}: {line}" for i, line in enumerate(lines, start))


def read_lines(root: Path, path: str, start: int, end: int) -> str:
    """行号从 1 起，两端均包含在内。末行超出文件时停在文件尾。"""
    if type(start) is not int or type(end) is not int or not 1 <= start <= end:
        raise ToolError("invalid_arguments")
    text = read_text(root, path)
    lines = text.removesuffix("\n").split("\n") if text else []
    if start > len(lines):
        raise ToolError("out_of_range")
    return _number(lines[start - 1 : end], start)


def _headings(lines: list[str]) -> Iterator[tuple[int, int, str]]:
    """只识别围栏外的 ATX 标题，保留嵌套层级和原始行号。"""
    fence = ""
    for i, line in enumerate(lines):
        marker = _FENCE.match(line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
        elif marker:
            fence = marker[1]
        elif title := _HEADING.match(line):
            text = re.sub(r"[ \t]+#+$", "", (title[2] or "").rstrip())
            yield i, len(title[1]), text


def read_docs(root: Path, path: str, heading: str) -> str:
    """按完整标题选取 Markdown 章节，包含下级内容。"""
    if not path.casefold().endswith(".md"):
        raise ToolError("unsupported_file")
    heading = re.sub(r"^#{1,6}\s+", "", heading.strip())
    _validate_term(heading)
    lines = read_text(root, path).removesuffix("\n").split("\n")
    titles = list(_headings(lines))
    matches = [(i, depth) for i, depth, text in titles if text.casefold() == heading.casefold()]
    if not matches:
        return ""
    if len(matches) > 1:
        raise ToolError("ambiguous_heading")
    start, level = matches[0]
    end = next((i for i, d, _ in titles if i > start and d <= level), len(lines))
    return _number(lines[start:end], start + 1)


def _definitions(root: Path, paths: list[str]) -> Iterator[Symbol]:
    for path, text in _scan(root, paths):
        if not path.endswith(".py"):
            raise ToolError("unsupported_file")
        try:
            yield from parse_symbols(path, text).values()
        except (SyntaxError, ValueError, RecursionError, OverflowError):
            raise ToolError("parse_failed") from None


def _match(root: Path, symbol: str, paths: list[str]) -> Iterator[Symbol]:
    if not all(part.isidentifier() for part in symbol.split(".")):
        raise ToolError("invalid_arguments")
    for item in _definitions(root, paths):
        name = item.name.partition(":")[2]
        if name == symbol or ("." not in symbol and name.endswith("." + symbol)):
            yield item


def _location(item: Symbol) -> str:
    return f"{item.name} L{item.start}-{item.end}"


def _python_paths(root: Path) -> list[str]:
    return [p for p in list_sources(root) if p.endswith(".py")]


def find_symbol(root: Path, symbol: str, path: str = "") -> str:
    paths = [path] if path else _python_paths(root)
    return _collect_matches(_location(s) for s in _match(root, symbol, paths))


def _resolve(root: Path, path: str, symbol: str) -> Symbol | None:
    entries = list(_match(root, symbol, [path]))
    if len(entries) > 1:
        raise ToolError("ambiguous_symbol")
    return entries[0] if entries else None


def read_symbol(root: Path, path: str, symbol: str) -> str:
    target = _resolve(root, path, symbol)
    return _number(target.code.split("\n"), target.start) if target else ""


def find_references(root: Path, path: str, symbol: str) -> str:
    """返回静态引用目标的定义，类聚合引用与内部方法同时命中时只列方法。"""
    target = _resolve(root, path, symbol)
    if not target:
        return ""
    callers = [item for item in _definitions(root, _python_paths(root)) if target.name in item.refs]
    owners = {item.name.rpartition(".")[0] for item in callers}
    return _collect_matches(_location(item) for item in callers if item.name not in owners)


def get_dependencies(root: Path, path: str, symbol: str) -> str:
    """只在授权清单内解析一跳引用。导入声明不能增加可读文件。"""
    target = _resolve(root, path, symbol)
    if not target or not target.refs:
        return ""
    wanted = {ref.partition(":")[0] for ref in target.refs}
    paths = [name for name in _python_paths(root) if name in wanted]
    return _collect_matches(
        _location(item) for item in _definitions(root, paths) if item.name in target.refs
    )
