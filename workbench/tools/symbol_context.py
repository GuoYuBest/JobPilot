"""在同一次授权扫描中返回 Python 定义和同名文本线索。"""

import keyword
import re
from collections.abc import Iterator
from pathlib import Path

from .source_tools import (
    _get_source,
    _location,
    _match,
    _number,
    _scan,
    _terms,
    _validate_term,
    format_sections,
    search_paths,
)
from .tool_reply import SEARCH_LIMIT
from .tool_scope import ToolError, normalize_path

_MAX_LOCATIONS = 8


def _scan_records(root: Path, paths: list[str], query: str) -> Iterator[tuple[int, str]]:
    word = re.compile(rf"\b{re.escape(query)}\b")
    locations: list[str] = []
    failed_locations: list[str] = []
    for name, text in _scan(root, paths):
        if not word.search(text):
            continue
        source = _get_source(name, text)
        hints = locations
        try:
            definitions = source.definitions
        except ToolError as exc:
            if exc.code != "parse_failed":
                raise
            hints = failed_locations
            definitions = []
        covered: set[int] = set()
        for symbol in _match(query, iter(definitions)):
            yield 0, _location(symbol)
            yield 0, _number(symbol.code.split("\n"), symbol.start)
            covered.update(range(symbol.start, symbol.end + 1))
        # 导入、注释和同名符号也可能命中，不推断运行时调用关系。
        group = 2 if name.startswith("tests/") else 1
        for number, line in enumerate(source.lines, 1):
            if not word.search(line):
                continue
            # 复用本次匹配的行号，额外保留一条用于判断截断，不保存备用正文。
            if len(hints) <= _MAX_LOCATIONS:
                hints.append(f"{name}:{number}")
            if not failed_locations and number not in covered:
                yield group, f"{name}:{number}: {line}"
    if failed_locations:
        rows = failed_locations + locations
        detail = ["Python 解析失败，仅列同名文本位置，不能确认定义。", *rows[:_MAX_LOCATIONS]]
        if len(rows) > _MAX_LOCATIONS:
            detail.append("… [truncated]")
        raise ToolError("parse_failed", "\n".join(detail))


def search_symbol_context(root: Path, query: str, path: str | list[str] = "") -> str:
    """标题和片段共用检索预算。只扫描原检索范围，不沿导入追加路径。"""
    _validate_term(query)
    if not query.isidentifier() or keyword.iskeyword(query):
        raise ToolError("invalid_arguments")
    if path != "" and any(normalize_path(root, p).casefold() == "uv.lock" for p in _terms(path)):
        raise ToolError("access_denied")
    paths = [name for name in search_paths(root, path) if name.endswith(".py")]
    titles = ("Python 定义", "引用线索（同名文本）", "测试线索（同名文本）")
    sections = [""] * len(titles)
    for group, row in _scan_records(root, paths, query):
        # 保留首次溢出的完整行，由 format_sections 统一标记截断。
        if len(sections[group]) < SEARCH_LIMIT:
            sections[group] = (sections[group] or titles[group]) + "\n" + row
    return format_sections(sections, limit=SEARCH_LIMIT, has_search=True)
