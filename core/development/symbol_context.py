"""在同一次授权扫描中返回 Python 定义和同名文本线索。"""

import keyword
import re
from collections.abc import Iterator
from pathlib import Path

from .source_tools import (
    _BATCH_LIMIT,
    _location,
    _match,
    _number,
    _scan,
    _Source,
    _terms,
    _validate_term,
    format_sections,
    search_paths,
)
from .tool_scope import ToolError, normalize_path


def _scan_records(root: Path, paths: list[str], query: str) -> Iterator[tuple[int, str]]:
    word = re.compile(rf"\b{re.escape(query)}\b")
    for name, text in _scan(root, paths):
        if not word.search(text):
            continue
        source = _Source(name, text)
        covered: set[int] = set()
        for symbol in _match(query, iter(source.definitions)):
            yield 0, _location(symbol)
            yield 0, _number(symbol.code.split("\n"), symbol.start)
            covered.update(range(symbol.start, symbol.end + 1))
        # 导入、注释和同名符号也可能命中，不推断运行时调用关系。
        group = 2 if name.startswith("tests/") else 1
        for number, line in enumerate(source.lines, 1):
            if number not in covered and word.search(line):
                yield group, f"{name}:{number}: {line}"


def search_symbol_context(root: Path, query: str, path: str | list[str] = "") -> str:
    """标题和片段共用批量读取预算。只扫描原检索范围，不沿导入追加路径。"""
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
        if len(sections[group]) < _BATCH_LIMIT:
            sections[group] = (sections[group] or titles[group]) + "\n" + row
    return format_sections(sections)
