"""角色沙箱中的只读工具。所有路径均通过宿主清单和快照边界核验。"""

import ast
import re
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import cached_property
from hashlib import sha256
from itertools import chain, groupby
from pathlib import Path
from typing import Any, Literal

from workbench.retrieval.code_index import Symbol, parse_symbols

from . import tool_cache
from .read_pages import truncate_file, truncate_search
from .tool_reply import BATCH_LIMIT, TRUNCATION_MARKER
from .tool_scope import (
    SECRET_LINE,
    ToolError,
    list_sources,
    matches_glob,
    normalize_path,
    read_locked_versions,
    read_text,
    redact_source,
    resolve_paths,
)

_MAX_FILES = 1024
_MAX_CHARS = 16 * 1024 * 1024
_MAX_MATCH_CHARS = 128 * 1024
_MAX_ITEMS = 8
_MAX_SOURCES = 64
_MAX_PER_SOURCE = 8
_RANGE = re.compile(r"([0-9]+)-([0-9]+)")
_FENCE = re.compile(r"^ {0,3}(\x60{3,}|~{3,})(.*)")
_HEADING = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*)|$)")


def _validate_term(term: str) -> None:
    if (
        not isinstance(term, str)
        or len(term) > 512
        or not term.strip()
        or any(ch in term for ch in "\r\n\0")
    ):
        raise ToolError("invalid_arguments")


def _terms(value: str | list[str]) -> list[str]:
    terms = [value] if isinstance(value, str) else value
    if not isinstance(terms, list) or not 1 <= len(terms) <= _MAX_ITEMS:
        raise ToolError("invalid_arguments")
    for term in terms:
        _validate_term(term)
    return list(dict.fromkeys(terms))


def search_paths(root: Path, path: str | list[str]) -> list[str]:
    if path == "":
        return list_sources(root)
    return sorted({name for item in _terms(path) for name in resolve_paths(root, item)})


def _scan(
    root: Path, paths: list[str], sources: dict[str, "_Source"] | None = None
) -> Iterator[tuple[str, str]]:
    if len(paths) > _MAX_FILES:
        raise ToolError("scan_limit")
    remaining = _MAX_CHARS
    for path in paths:
        source = sources[path].text if sources and path in sources else read_text(root, path)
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
            rows.append("… [truncated]")
            break
        rows.append(entry)
        remaining -= len(entry) + 1
    return "\n".join(rows)


def search_files(root: Path, pattern: str | list[str]) -> str:
    """多个文件模式只遍历一次受信清单，同一路径最多返回一次。"""
    patterns = {term.replace("\\", "/").casefold() for term in _terms(pattern)}
    choices = [(term, term if "/" in term else "**/" + term) for term in patterns]
    return _collect_matches(
        name
        for name in list_sources(root)
        if any(
            term in name.casefold() or matches_glob(name.casefold(), glob) for term, glob in choices
        )
    )


def _matcher(terms: list[str], whole_word: bool) -> Callable[[str], bool]:
    if whole_word:
        pattern = re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, terms)) + r")(?!\w)")
        return lambda line: pattern.search(line) is not None
    return lambda line: any(term in line for term in terms)


def _match_lines(
    source: "_Source", matches: Callable[[str], bool], context_lines: int
) -> Iterator[str]:
    name, lines = source.path, source.lines
    last_emitted = 0
    context_end = 0
    for number, line in enumerate(lines, 1):
        if matches(line):
            # 只补尚未返回的前文。后文逐行判断，避免把下一处命中标成邻行。
            for previous in range(max(last_emitted + 1, number - context_lines), number):
                yield f"{name}:{previous}- {lines[previous - 1]}"
            yield f"{name}:{number}: {line}"
            context_end = number + context_lines
        elif number <= context_end:
            yield f"{name}:{number}- {line}"
        else:
            continue
        last_emitted = number


def _search_source(
    source: "_Source", terms: list[str], whole_word: bool, context_lines: int
) -> Iterator[str]:
    # 范围及配对已逐次核验，单个文件内仅词的并集、整词开关和邻行数决定结果。
    key = (tuple(sorted(terms)), whole_word, context_lines)
    if cached := source.searches.get(key):
        yield from source.reuse("search", cached)
        return
    entries = _match_lines(source, _matcher(terms, whole_word), context_lines)
    if not source.is_shared:
        yield from entries
        return
    rows = []
    remaining = BATCH_LIMIT
    for row in entries:
        yield row
        if len(row) > remaining or SECRET_LINE.search(row):
            yield from entries
            return
        rows.append(row)
        remaining -= len(row) + 1
    # 外层按全批预算提前停止迭代时不会到达这里，不会把部分命中当作完整结果。
    _remember(source.searches, key, tuple(rows))


def search_code(
    root: Path,
    query: str | list[str],
    path: str | list[str] = "",
    context_lines: int = 0,
    paired: bool = False,
    whole_word: bool = False,
    auto_read: bool = False,
) -> str:
    """按单行字面量取并集，可附前后各至多五行。重叠行只返回一次。"""
    return _search_text(root, query, path, context_lines, {}, paired, whole_word, auto_read)


def _compact_matches(text: str) -> str:
    """仅压缩检索生成的路径前缀。清单路径不含冒号，源码行内的冒号和缩进原样保留。"""
    rows = []
    for path, group in groupby(text.split("\n"), key=lambda row: row.partition(":")[0]):
        lines = list(group)
        # 路径本身触发凭据遮盖时，仍让每一行带上路径并整行脱敏。
        if len(lines) == 1 or not lines[0].startswith(path + ":") or SECRET_LINE.search(path + ":"):
            rows.extend(lines)
        else:
            rows.append(path + ":")
            rows.extend(line[len(path) + 1 :] for line in lines)
    return "\n".join(rows)


def _search_scope(
    root: Path, query: str | list[str], path: str | list[str], paired: bool
) -> dict[str, list[str]]:
    terms = _terms(query)
    if paired:
        if not isinstance(path, list) or not isinstance(query, list) or len(query) != len(path):
            raise ToolError("invalid_arguments")
        _terms(path)
        # 必须先配对再去重。一个词可以查多处，同一文件也可能命中多个范围。
        scoped: dict[str, list[str]] = {}
        for term, item in zip(query, path, strict=True):
            target = normalize_path(root, item)
            names = [target] if target == "uv.lock" else resolve_paths(root, target)
            for name in names:
                selected = scoped.setdefault(name, [])
                if term not in selected:
                    selected.append(term)
        return scoped
    if path == "":
        return dict.fromkeys(list_sources(root), terms)
    targets = [normalize_path(root, item) for item in _terms(path)]
    sources = [p for p in targets if p != "uv.lock"]
    scoped = dict.fromkeys(search_paths(root, sources) if sources else [], terms)
    if "uv.lock" in targets:
        scoped["uv.lock"] = terms
    return scoped


def _search_text(
    root: Path,
    query: str | list[str],
    path: str | list[str],
    context_lines: int,
    snapshots: dict[str, "_Source"],
    paired: bool,
    whole_word: bool,
    auto_read: bool,
) -> str:
    if (
        type(context_lines) is not int
        or not 0 <= context_lines <= 5
        or type(paired) is not bool
        or type(whole_word) is not bool
        or type(auto_read) is not bool
        or (auto_read and (not isinstance(query, str) or context_lines or paired))
    ):
        raise ToolError("invalid_arguments")
    scoped = _search_scope(root, query, path, paired)
    # 锁文件只开放显式版本检索。摘要没有源文件行号，不能作为源码坐标返回。
    locked = []
    if lock_terms := scoped.pop("uv.lock", None):
        matches_lock = _matcher(lock_terms, whole_word)
        locked = [
            f"uv.lock [版本摘要] {line}"
            for line in read_locked_versions(root).splitlines()
            if matches_lock(line)
        ]
    sources = (
        snapshots.get(name) or _get_source(name, text, prioritize=len(scoped) <= _MAX_ITEMS)
        for name, text in _scan(root, sorted(scoped), snapshots)
    )
    if auto_read and isinstance(query, str) and lock_terms is None:
        return _auto_matches(sources, query, whole_word)
    matches = (
        row
        for source in sources
        for row in _search_source(source, scoped[source.path], whole_word, context_lines)
    )
    return _compact_matches(_collect_matches(chain(locked, matches)))


def read_file(root: Path, path: str) -> str:
    return read_text(root, path)


type _Saved[T] = tuple[object | None, T]
type _Search = tuple[tuple[str, ...], bool, int]


def _remember[K, T](entries: dict[K, _Saved[T]], key: K, value: T) -> None:
    if len(entries) >= _MAX_PER_SOURCE:
        del entries[next(iter(entries))]
    entries[key] = tool_cache.current_read_token(), value


@dataclass
class _Source:
    """同一路径同一版本的解析与完整片段，只在本次沙箱内存中使用。"""

    path: str
    text: str
    is_shared: bool = False
    sections: dict[tuple[str, str], _Saved[str]] = field(default_factory=dict)
    searches: dict[_Search, _Saved[tuple[str, ...]]] = field(default_factory=dict)
    _symbols: _Saved[list[Symbol]] | None = None
    definition_counts: Counter[str] = field(default_factory=Counter)

    def _count_definitions(self, path: str, tree: ast.Module) -> None:
        # 索引不收录局部、条件和同名重复定义，自动展开前仍须计入歧义判断。
        self.definition_counts = Counter(
            node.name
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
        )

    def reuse[T](self, kind: Literal["section", "search", "ast"], saved: _Saved[T]) -> T:
        token, value = saved
        if token is not tool_cache.current_read_token():
            tool_cache.observe_reuse(self.path, kind)
        return value

    @cached_property
    def snapshot(self) -> str:
        return sha256(self.text.encode()).hexdigest()

    @cached_property
    def lines(self) -> list[str]:
        return self.text.removesuffix("\n").split("\n") if self.text else []

    @property
    def definitions(self) -> list[Symbol]:
        if not self.path.endswith(".py"):
            raise ToolError("unsupported_file")
        if self._symbols is not None:
            return self.reuse("ast", self._symbols)
        try:
            symbols = list(
                parse_symbols(self.path, self.text, on_tree=self._count_definitions).values()
            )
        except (SyntaxError, ValueError, RecursionError, OverflowError):
            raise ToolError("parse_failed") from None
        self._symbols = tool_cache.current_read_token(), symbols
        return symbols


_parsed: ContextVar[dict[str, _Source] | None] = ContextVar("batch_sources", default=None)


@contextmanager
def share_sources() -> Iterator[None]:
    """当前沙箱串行复用，内层批次沿用外层作用域，授权与内容读取仍逐项执行。"""
    if _parsed.get() is not None:
        yield
        return
    sources: dict[str, _Source] = {}
    token = _parsed.set(sources)
    try:
        yield
    finally:
        sources.clear()
        _parsed.reset(token)


def _get_source(path: str, text: str, *, prioritize: bool = False) -> _Source:
    sources = _parsed.get()
    previous = sources.get(path) if sources is not None else None
    if previous is not None and previous.text == text:
        if prioritize and sources is not None:
            sources[path] = sources.pop(path)
        tool_cache.observe_source(path, "same")
        return previous
    tool_cache.observe_source(path, "changed" if previous is not None else "cold")
    if sources is None:
        return _Source(path, text)
    # 新版本超出容量也立即废弃旧版本。逐份比较最新正文，不依赖时间戳。
    sources.pop(path, None)
    if len(text) > 64 * 1024:
        return _Source(path, text)
    if len(sources) >= _MAX_SOURCES:
        # 大范围扫描不挤掉已有条目。点名文件和小范围查询可以置换最早的条目。
        if not prioritize:
            return _Source(path, text)
        del sources[next(iter(sources))]
    source = _Source(path, text, is_shared=True)
    if previous is not None:
        # 只核对已有的明确行选择器，最多 8 个。两次取相同闭区间，含文件尾变长或缩短。
        # 符号绑定、章节边界及搜索可能受段外改动影响，不能依靠局部相等复用。
        for key, saved in previous.sections.items():
            marker, selector = key
            if marker == ":" and (bounds := _RANGE.fullmatch(selector)):
                start, end = map(int, bounds.groups())
                if previous.lines[start - 1 : end] == source.lines[start - 1 : end]:
                    source.sections[key] = saved
    sources[path] = source
    return source


def _number(lines: list[str], start: int) -> str:
    return "\n".join(f"{i}: {line}" for i, line in enumerate(lines, start))


def read_lines(root: Path, path: str, start: int, end: int) -> str:
    """行号从 1 起，两端均包含在内。末行超出文件时停在文件尾。"""
    return _range_text(_get_source(path, read_text(root, path), prioritize=True), start, end)


def _range_text(source: _Source, start: int, end: int) -> str:
    if type(start) is not int or type(end) is not int or not 1 <= start <= end:
        raise ToolError("invalid_arguments")
    if start > len(source.lines):
        raise ToolError("out_of_range", f"lines={len(source.lines)}")
    return _number(source.lines[start - 1 : end], start)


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
    return _section_text(_get_source(path, read_text(root, path), prioritize=True), heading)


def _section_text(source: _Source, heading: str) -> str:
    if not source.path.casefold().endswith(".md"):
        raise ToolError("unsupported_file")
    heading = re.sub(r"^#{1,6}\s+", "", heading.strip())
    _validate_term(heading)
    lines = source.lines
    titles = list(_headings(lines))
    matches = [(i, depth) for i, depth, text in titles if text.casefold() == heading.casefold()]
    if not matches:
        return ""
    if len(matches) > 1:
        raise ToolError("ambiguous_heading")
    start, level = matches[0]
    end = _heading_end(titles, start, level, len(lines))
    return _number(lines[start:end], start + 1)


def _heading_end(titles: list[tuple[int, int, str]], start: int, level: int, size: int) -> int:
    return next((i for i, d, _ in titles if i > start and d <= level), size)


def _definitions(root: Path, paths: list[str]) -> Iterator[Symbol]:
    for path, text in _scan(root, paths):
        yield from _get_source(path, text).definitions


def _match(symbol: str, definitions: Iterator[Symbol]) -> Iterator[Symbol]:
    if not all(part.isidentifier() for part in symbol.split(".")):
        raise ToolError("invalid_arguments")
    for item in definitions:
        name = item.name.partition(":")[2]
        if name == symbol or ("." not in symbol and name.endswith("." + symbol)):
            yield item


def _location(item: Symbol) -> str:
    return f"{item.name} L{item.start}-{item.end}"


def _hit_range(source: _Source, line: int) -> tuple[int, int]:
    """单处命中时取最内层定义或章节。其他文本只看邻行。"""
    if source.path.endswith(".py"):
        scopes = [s for s in source.definitions if s.start <= line <= s.end]
        if scopes:
            target = min(scopes, key=lambda s: s.end - s.start)
            return target.start, target.end
    if source.path.casefold().endswith(".md"):
        headings = list(_headings(source.lines))
        for start, depth, _ in reversed(headings):
            if start < line:
                return start + 1, _heading_end(headings, start, depth, len(source.lines))
    return max(1, line - 3), min(len(source.lines), line + 5)


def _auto_matches(sources: Iterator[_Source], query: str, whole_word: bool) -> str:
    """只展开当前搜索范围内的唯一 Python 定义或唯一命中，不按源码文本拼接路径。"""
    first: _Source | None = None
    target: tuple[_Source, int, int] | None = None
    definitions = 0

    def scan() -> Iterator[str]:
        nonlocal first, target, definitions
        for source in sources:
            matches = _search_source(source, [query], whole_word, 0)
            row = next(matches, None)
            if row is None:
                continue
            if first is None:
                first = source
            if definitions < 2 and query.isidentifier() and source.path.endswith(".py"):
                symbols = source.definitions
                definitions += source.definition_counts[query]
                if symbol := next(_match(query, iter(symbols)), None):
                    target = source, symbol.start, symbol.end
            yield row
            yield from matches

    text = _collect_matches(scan())
    if first is None or definitions > 1 or text.endswith("… [truncated]"):
        return _compact_matches(text)
    if target is None:
        if "\n" in text:
            return _compact_matches(text)
        source = first
        # 路径与行号均由 _match_lines 添加，绝不解析命中正文。
        number = int(text[len(source.path) + 1 :].partition(":")[0])
        start, end = _hit_range(source, number)
    else:
        source, start, end = target
    # 保留原命中标记，其他行标作邻行。展开段优先，避免前面的引用挤掉目标。
    prefix = source.path + ":"
    hits = set()
    rest = []
    for row in text.split("\n"):
        if (
            row.startswith(prefix)
            and start <= (number := int(row[len(prefix) :].partition(":")[0])) <= end
        ):
            hits.add(number)
        else:
            rest.append(row)
    order: Iterator[int] = iter(range(start, end + 1))
    if hits:
        anchor = min(hits)
        # 长定义或章节可能在命中之前就被搜索预算截断，先交付命中行，原行号不变。
        if (
            sum(len(line) + 8 for line in source.lines[start - 1 : anchor - 1])
            > BATCH_LIMIT // _MAX_ITEMS
        ):
            order = chain([anchor], range(start, anchor), range(anchor + 1, end + 1))
    expanded = (f"{prefix}{i}{':' if i in hits else '-'} {source.lines[i - 1]}" for i in order)
    return _compact_matches(_collect_matches(chain(expanded, rest)))


def _python_paths(root: Path) -> list[str]:
    return [p for p in list_sources(root) if p.endswith(".py")]


def find_symbol(root: Path, symbol: str, path: str | list[str] = "") -> str:
    names = search_paths(root, path)
    # 直接指定文件仍按原接口报告不支持的类型，目录和通配符则只查 Python。
    if isinstance(path, str) and path and names == [normalize_path(root, path)]:
        paths = names
    else:
        paths = [name for name in names if name.endswith(".py")]
    return _collect_matches(_location(s) for s in _match(symbol, _definitions(root, paths)))


def _load(root: Path, path: str) -> _Source:
    path = normalize_path(root, path)
    return _get_source(path, read_text(root, path), prioritize=True)


def _resolve(source: _Source, symbol: str) -> Symbol | None:
    entries = list(_match(symbol, iter(source.definitions)))
    if len(entries) > 1:
        raise ToolError("ambiguous_symbol")
    return entries[0] if entries else None


def read_symbol(root: Path, path: str, symbol: str) -> str:
    return _symbol_text(_load(root, path), symbol)


def _symbol_text(source: _Source, symbol: str) -> str:
    target = _resolve(source, symbol)
    return _number(target.code.split("\n"), target.start) if target else ""


def _location_text(source: _Source, symbol: str, line: str) -> str:
    """行号仅是提示。定义移动后按当前 AST 核实，非定义处仅展示同名文本邻行。"""
    if not re.fullmatch(r"[1-9][0-9]{0,9}", line) or not all(
        part.isidentifier() for part in symbol.split(".")
    ):
        raise ToolError("invalid_arguments")
    if source.path.endswith(".py"):
        target = _resolve(source, symbol)
        if target:
            return _location(target) + "\n" + _number(target.code.split("\n"), target.start)
    number = int(line)
    name = symbol.rpartition(".")[2]
    if number > len(source.lines) or not re.search(
        rf"\b{re.escape(name)}\b", source.lines[number - 1]
    ):
        return ""
    return "仅同名文本，须核实作用域\n" + _range_text(source, max(1, number - 3), number + 5)


@dataclass(frozen=True)
class _Selection:
    source: _Source
    text: str
    numbered: bool
    has_heading: bool = False

    @property
    def body(self) -> str:
        # 定位提示的首行由 _location_text 生成，不是源码行。
        return self.text.partition("\n")[2] if self.has_heading else self.text

    @property
    def first_line(self) -> int:
        # 只读取宿主添加的编号，不解析整文件正文中的相似前缀。
        return int(self.body.partition(": ")[0]) if self.numbered or self.has_heading else 1


def _split_item(root: Path, item: str) -> tuple[str, str, str]:
    _validate_term(item)
    path, marker, selector = item.partition("#")
    if not marker and path.rfind(":") > 1:
        path, marker, selector = path.rpartition(":")
    return normalize_path(root, path), marker, selector


def query_identity(root: Path, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """只归一化已通过参数契约的等价调用。沙箱仍核验原请求，失败项保持原序。"""
    if name not in ("read_batch", "inspect_code", "search_code", "find_symbol", "search_files"):
        return arguments
    identity = arguments.copy()
    try:
        if name == "search_files":
            # 折叠可能变长，先校验原值。模式不按文件路径处理。
            patterns = _terms(arguments["pattern"])
            identity["pattern"] = sorted({p.replace("\\", "/").casefold() for p in patterns})
            return identity
        if "items" in arguments:
            identity["items"] = [_split_item(root, item) for item in arguments["items"]]
        paired = arguments.get("paired")
        path = arguments.get("path")
        if path:
            if isinstance(path, list):
                paths = [normalize_path(root, p) for p in path]
                if not paired:
                    # 多路径失败按原序报告，find_symbol 对显式文件和数组的类型检查不同。
                    paths = list(dict.fromkeys(paths))
                identity["path"] = (
                    paths[0] if not paired and len(paths) == 1 and name != "find_symbol" else paths
                )
            else:
                identity["path"] = normalize_path(root, path)
        query = arguments.get("query")
        if paired and isinstance(query, list) and isinstance(path, list):
            # 同一范围查多词、同一词查多范围均等价于并集。先验证原配对，
            # 再保序去重路径，不能把不同范围的不同词做笛卡尔积。
            _terms(path)
            terms = _terms(query)
            paths = list(dict.fromkeys(identity["path"]))
            if len(paths) == 1 or len(terms) == 1:
                identity["paired"] = False
                identity["path"] = paths[0] if len(paths) == 1 else paths
        if isinstance(query, list) and not identity.get("paired") and not arguments.get("symbol"):
            # 字面量并集不依赖顺序。配对检索必须保留词与路径的位置。
            terms = sorted(_terms(query))
            identity["query"] = terms[0] if len(terms) == 1 else terms
    except ToolError:
        # 词或路径无效时交由原工具逐项报告；不能用有效调用代替。
        return arguments
    return identity


def _select_text(source: _Source, marker: str, selector: str) -> str:
    if not marker:
        return source.text
    if marker == "#":
        return _section_text(source, selector)
    if "@" in selector:
        symbol, _, line = selector.partition("@")
        return _location_text(source, symbol, line)
    if match := _RANGE.fullmatch(selector):
        return _range_text(source, int(match[1]), int(match[2]))
    return _symbol_text(source, selector)


def _read_item(root: Path, item: str, sources: dict[str, _Source]) -> _Selection:
    path, marker, selector = _split_item(root, item)
    if path not in sources:
        sources[path] = _get_source(path, read_text(root, path), prioritize=True)
    source = sources[path]
    key = marker, selector
    if cached := source.sections.get(key):
        text = source.reuse("section", cached)
    else:
        text = _select_text(source, marker, selector)
        if source.is_shared and text and len(text) <= BATCH_LIMIT and not SECRET_LINE.search(text):
            _remember(source.sections, key, text)
    return _Selection(
        source, text, _numbered_item(marker, selector), marker == ":" and "@" in selector
    )


def _numbered_item(marker: str, selector: str) -> bool:
    return marker == "#" or (marker == ":" and "@" not in selector)


def verified_ranges(root: Path, parts: list[tool_cache.Part]) -> list[tool_cache.ReadRange]:
    """仅从完整段的逐行编号核实明确区间，末行超过文件长度时按实际返回计。"""
    ranges = []
    for part in parts:
        path, marker, selector = part.selector
        if marker != ":" or not (match := _RANGE.fullmatch(selector)):
            continue
        start, end = map(int, match.groups())
        rows = part.text.split("\n")
        stop = start + len(rows)
        if 1 <= start <= stop - 1 <= end and all(
            row.startswith(f"{i}: ") for i, row in enumerate(rows, start)
        ):
            version = tool_cache.query_key(root, path, {"digest": part.digest})
            ranges.append((version, range(start, stop)))
    return ranges


def _complete_parts(sections: Sequence[str | ToolError | _Selection], result: str) -> list[str]:
    # 源码可能自带分隔标记，不能靠搜索标签反推边界。
    parts = [s.text for s in sections if isinstance(s, _Selection)]
    if (
        all(parts)
        and sum(map(len, parts)) <= len(result)
        and result == "\n".join(f"[{i} ok]\n{s}" for i, s in enumerate(parts, 1))
    ):
        return parts
    return []


def replay_batch(
    items: list[tool_cache.Selector],
    parts: list[tool_cache.Part],
    *,
    indexed: list[tool_cache.Part] | None = None,
) -> str | None:
    """原选项可以重排。新行区间须逐行已知，不能用片段推断文件末尾、标题或符号。"""
    known = {part.selector: part.text for part in parts}
    sections: list[_Selection] = []
    for path, marker, selector in items:
        text = known.get((path, marker, selector))
        if text is None:
            bounds = _RANGE.fullmatch(selector) if marker == ":" else None
            if not bounds:
                return None
            start, end = map(int, bounds.groups())
            rows: dict[int, str] = {}
            for (name, kind, key), body in known.items():
                if name != path:
                    continue
                if not kind:
                    rows.update(enumerate(_Source(path, body).lines, 1))
                elif _numbered_item(kind, key):
                    for row in body.split("\n"):
                        number, sep, line = row.partition(": ")
                        if not sep or not re.fullmatch("[1-9][0-9]{0,6}", number):
                            return None
                        rows[int(number)] = line
            if not 1 <= start <= end or end - start >= len(rows):
                return None
            try:
                text = _number([rows[i] for i in range(start, end + 1)], start)
            except KeyError:
                return None
        sections.append(_Selection(_Source(path, ""), text, _numbered_item(marker, selector)))
    # 拼接后若需要截断，交由沙箱从同一份完整快照生成缺口和摘要。
    if sum(len(part.text) + len("[1 ok]\n") + 1 for part in sections) - 1 > BATCH_LIMIT:
        return None
    result = format_sections(sections)
    if indexed is not None and (texts := _complete_parts(sections, result)):
        files = {part.selector[0]: part.digest for part in parts}
        indexed.extend(
            tool_cache.index_batch(items, texts, [files[path] for path in sorted(files)])
        )
    return result


def _section_error(exc: ToolError | OSError | UnicodeError) -> ToolError:
    if isinstance(exc, ToolError):
        return exc
    return ToolError("access_denied" if isinstance(exc, PermissionError) else "read_failed")


def _read_sections(
    root: Path, items: list[str], sources: dict[str, _Source]
) -> list[str | ToolError | _Selection]:
    if not isinstance(items, list) or not 1 <= len(items) <= _MAX_ITEMS:
        raise ToolError("invalid_arguments")
    sections: list[str | ToolError | _Selection] = []
    for item in items:
        try:
            sections.append(_read_item(root, item, sources))
        except (ToolError, OSError, UnicodeError) as exc:
            sections.append(_section_error(exc))
    return sections


def read_batch(root: Path, items: list[str]) -> str:
    """同批按序读取文件、起止行、Python 符号或 Markdown 章节。保留失败项及成功片段。"""
    sections = _read_sections(root, items, {})
    result = format_sections(sections)
    if parts := _complete_parts(sections, result):
        tool_cache.observe_batch([len(s) for s in parts])
    return result


def read_remaining(root: Path, item: str, snapshot: str, start: int, end: int) -> str:
    """重新核准原选择，仅在同一快照内截取指定缺口。宿主另行核对票据与已读区间。"""
    if type(start) is not int or type(end) is not int or not 1 <= start <= end:
        raise ToolError("invalid_arguments")
    selected = _read_item(root, item, {})
    if selected.source.snapshot != snapshot:
        raise ToolError("invalid_arguments", "原文件已变化，请重新核实定位。")
    if not selected.text:
        raise ToolError("invalid_arguments", "原定位不可用。")
    first = selected.first_line
    last = first + selected.body.removesuffix("\n").count("\n")
    if not first <= start <= end <= last:
        raise ToolError("invalid_arguments", "续读范围超出原选择。")
    text = _range_text(selected.source, start, end)
    return format_sections([_Selection(selected.source, text, True)])


def inspect_code(
    root: Path,
    query: str | list[str],
    items: list[str],
    path: str | list[str] = "",
    context_lines: int = 0,
    paired: bool = False,
    whole_word: bool = False,
    auto_read: bool = False,
) -> str:
    """第一个分段留给检索，共用同文件快照。任一分段失败仍返回已核实的其他段。"""
    if not isinstance(items, list) or len(items) >= _MAX_ITEMS:
        raise ToolError("invalid_arguments")
    sources: dict[str, _Source] = {}
    sections = _read_sections(root, items, sources)
    try:
        matches = _search_text(
            root, query, path, context_lines, sources, paired, whole_word, auto_read
        )
    except (ToolError, OSError, UnicodeError) as exc:
        sections.insert(0, _section_error(exc))
    else:
        sections.insert(0, matches)
    return format_sections(sections, has_search=True, auto_read=auto_read)


def _compact_expansion(rows: list[str], sections: Sequence[str | ToolError | _Selection]) -> None:
    """只移除另段原样交付的邻行。命中行和截断段均不改动。"""
    if not rows[0].startswith("[1 ok]\n"):
        return
    label, path, *lines = rows[0].split("\n")
    if not path.endswith(":"):
        return
    covered: set[str] = set()
    for index, section in enumerate(sections[1:], 2):
        if (
            isinstance(section, _Selection)
            and section.source.path + ":" == path
            and section.text
            and rows[index - 1] == f"[{index} ok]\n{section.text}"
            and "[redacted]" not in section.text
        ):
            start = section.first_line
            end = start + section.body.removesuffix("\n").count("\n")
            covered.update(f"{i}- {section.source.lines[i - 1]}" for i in range(start, end + 1))
    if covered:
        # 搜索段只有首个文件含展开的邻行，其他文件仅有带冒号的字面命中。
        rows[0] = "\n".join([label, path, *(line for line in lines if line not in covered)])


def _compact_numbered(rows: list[str], numbered: dict[int, str]) -> None:
    """仅引用同文件前段中完整出现的连续行，保留每项的状态和原行号。"""
    for i, path in numbered.items():
        label, _, text = rows[i - 1].partition("\n")
        if label != f"[{i} ok]" or "[redacted]" in text or SECRET_LINE.search(text):
            continue
        start = text.partition(":")[0]
        end = text.rpartition("\n")[2].partition(":")[0]
        reference = f"L{start}-{end} 见"
        for previous, other in numbered.items():
            if previous >= i:
                break
            if (
                path == other
                and rows[previous - 1].startswith(f"[{previous} ok]\n")
                and f"\n{text}\n" in rows[previous - 1] + "\n"
            ):
                summary = f"{reference}[{previous}]"
                if len(summary) < len(text):
                    rows[i - 1] = f"{label}\n{summary}"
                break


def _join_sections(
    rows: list[str],
    sections: Sequence[str | ToolError | _Selection],
    numbered: dict[int, str],
    auto_read: bool,
) -> str:
    if numbered:
        _compact_numbered(rows, numbered)
    if auto_read:
        _compact_expansion(rows, sections)
    return "\n".join(rows)


def format_sections(
    sections: Sequence[str | ToolError | _Selection],
    *,
    limit: int = BATCH_LIMIT,
    has_search: bool = False,
    auto_read: bool = False,
) -> str:
    """按原序编号。短段的剩余额度由长段均分，整批只上报首个错误码。"""
    if isinstance(sections, str) or not 1 <= len(sections) <= _MAX_ITEMS:
        raise ToolError("invalid_arguments")
    rows = [""] * len(sections)
    matches: list[tuple[int, str]] = []
    numbered: dict[int, str] = {}
    first_error = None
    for i, section in enumerate(sections, 1):
        if isinstance(section, _Selection):
            if section.numbered:
                numbered[i] = section.source.path
            section = section.text
        if isinstance(section, ToolError):
            first_error = first_error or section.code
            rows[i - 1] = f"[{i} error={section.code}]"
            if section.code == "out_of_range" and re.fullmatch(r"lines=[0-9]{1,6}", section.detail):
                rows[i - 1] += f" {section.detail}"
        elif not section:
            rows[i - 1] = f"[{i} empty]"
        else:
            matches.append((i, section))

    # 先扣错误、空项和项间换行。按长度分配，按原序写回。
    remaining = limit - sum(map(len, rows)) - (len(rows) - 1)
    # 相互覆盖的长段若先分页，双方都可能丢失可引用的原文。只接受整批无损交付，
    # 否则用未改动的原段分页，避免生成无效缺口或把截断项当成引用依据。
    if (
        not first_error
        and (auto_read or len(numbered) > len(set(numbered.values())))
        and sum(len(text) + len(f"[{i} ok]\n") for i, text in matches) > remaining
        and all(
            len(text) <= (2 * limit if auto_read and i == 1 else limit)
            and not TRUNCATION_MARKER.search(text)
            and "[redacted]" not in text
            and redact_source(text) == text
            for i, text in matches
        )
    ):
        complete = rows.copy()
        for i, text in matches:
            complete[i - 1] = f"[{i} ok]\n{text}"
        result = _join_sections(complete, sections, numbered, auto_read)
        if len(result) <= limit:
            return result
    matches.sort(key=lambda pair: len(pair[1]))
    # 短段略超均额时优先给足，后续更长项仍至少保留初始均额的 3/4。
    minimum = remaining * 3 // (4 * max(len(matches), 1))
    for used, (i, text) in enumerate(matches):
        pending = len(matches) - used
        budget = remaining // pending
        allowance = min(budget * 115 // 100, remaining - (pending - 1) * minimum)
        label = f"[{i} ok]\n"
        original = sections[i - 1]
        safe = redact_source(text) if len(text) + len(label) <= allowance else None
        if (
            safe is None
            or len(safe) + len(label) > allowance
            or (has_search and isinstance(original, str) and text.endswith("… [truncated]"))
        ):
            # 只截整行，不能把凭据行截成外层遮盖器无法识别的半行。
            label = f"[{i} truncated]\n"
            room = budget - len(label)
            if isinstance(original, _Selection):
                text = truncate_file(
                    original.text,
                    i,
                    room,
                    first_line=original.first_line,
                    snapshot=original.source.snapshot,
                    full_budget=limit - len(f"[{i} ok]\n"),
                    has_heading=original.has_heading,
                    numbered=original.numbered,
                )
            elif has_search:
                text = truncate_search(text, i, room)
            else:
                end = text.rfind("\n", 0, room + 1)
                text = text[: max(end, 0)]
        else:
            text = safe
        rows[i - 1] = label + text
        remaining -= len(rows[i - 1])
    result = _join_sections(rows, sections, numbered, auto_read)
    if first_error:
        raise ToolError(first_error, result)
    return result if matches else ""


def find_references(root: Path, path: str, symbol: str) -> str:
    """返回静态引用目标的定义，类聚合引用与内部方法同时命中时只列方法。"""
    target = _resolve(_load(root, path), symbol)
    if not target:
        return ""
    callers = [item for item in _definitions(root, _python_paths(root)) if target.name in item.refs]
    owners = {item.name.rpartition(".")[0] for item in callers}
    return _collect_matches(_location(item) for item in callers if item.name not in owners)


def get_dependencies(root: Path, path: str, symbol: str) -> str:
    """只在授权清单内解析一跳引用。导入声明不能增加可读文件。"""
    target = _resolve(_load(root, path), symbol)
    if not target or not target.refs:
        return ""
    wanted = {ref.partition(":")[0] for ref in target.refs}
    paths = [name for name in _python_paths(root) if name in wanted]
    return _collect_matches(
        _location(item) for item in _definitions(root, paths) if item.name in target.refs
    )
