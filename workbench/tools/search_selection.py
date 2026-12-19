"""按完整字面量检索结果制作坐标卡，选段后保留可核对的命中位置。"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from itertools import pairwise

from workbench.logger.retrieval_metrics import SkipReason
from workbench.retrieval.index import _is_test

from .retrieval_scope import is_public_source
from .tool_reply import ReadGap, get_text_limit
from .tool_scope import _allowed, redact_source

_MIN_SEARCH_CHARS = 2400
_ROW = re.compile(r"([1-9][0-9]{0,7})([:-]) .*")
_LABEL = re.compile(r"^\[[0-9]+[^\n]*", re.MULTILINE)
_NOTICE = "… [truncated] 仅列坐标的文件已省略正文。以相同参数重调可取当前完整搜索结果。"


@dataclass(frozen=True, repr=False)
class SearchSelection:
    paths: tuple[str, ...]
    cards: list[str]
    _blocks: tuple[str, ...]
    _tail: str

    def render(self, picks: tuple[int, ...]) -> tuple[str, ReadGap] | None:
        """编号从 1 开始。保持文件原序，不使用模型提供的路径或正文。"""
        count = len(self._blocks)
        if (
            not isinstance(picks, tuple)
            or not 1 <= len(picks) <= 3
            or len(picks) >= count
            or any(type(i) is not int or not 1 <= i <= count for i in picks)
            or len(set(picks)) != len(picks)
        ):
            return None
        kept = [block for i, block in enumerate(self._blocks, 1) if i in picks]
        rows = [
            block if i in picks else self.cards[i - 1] for i, block in enumerate(self._blocks, 1)
        ]
        prefix = "[1 truncated]\n" if self._tail else ""
        result = prefix + "\n".join([*rows, _NOTICE])
        total = len("\n".join(self._blocks))
        # 先保证加上标记也不会突破原工具的字符上限。封装后的收益由调用方复核。
        if len(result) >= total + (len("[1 ok]\n") if self._tail else 0):
            return None
        gap = ReadGap(
            section=1,
            reason="search",
            total_chars=total,
            returned_chars=len("\n".join(kept)),
        )
        return result + self._tail, gap


def _match_lines(rows: list[str]) -> list[str]:
    """邻行只随本文件的原文一起保留，不把它们列为命中。"""
    hits = []
    previous = 0
    for row in rows:
        match = _ROW.fullmatch(row)
        if not match or int(match[1]) <= previous:
            return []
        previous = int(match[1])
        if match[2] == ":":
            hits.append("L" + match[1])
    return hits


def parse_search(
    name: str, text: str, *, on_skip: Callable[[SkipReason], None] | None = None
) -> SearchSelection | None:
    """只接受 _compact_matches 的单行文件或分组文件，搜读工具只解析首段。"""

    result = _classify_search(name, text)
    if isinstance(result, SearchSelection):
        return result
    if on_skip is not None:
        on_skip(result)
    return None


def _classify_search(name: str, text: str) -> SearchSelection | SkipReason:
    if (
        name not in ("search_code", "inspect_code")
        or len(text) > get_text_limit(name)
        or "\r" in text
        or "\0" in text
    ):
        return "search_format"
    if "… [truncated]" in text:
        return "search_gap"
    if "[redacted]" in text or redact_source(text) != text:
        return "search_private"
    tail = ""
    if name == "inspect_code":
        # 只把独占一行的标签作为分隔，命中行和邻行都带原行号。
        labels = list(_LABEL.finditer(text))
        if text.startswith("[1 empty]\n"):
            return "search_empty"
        if (
            not text.startswith("[1 ok]\n")
            or not 2 <= len(labels) <= 8
            or any(label[0] != f"[{i} ok]" for i, label in enumerate(labels, 1))
            or labels[-1].end() + 1 >= len(text)
        ):
            return "search_format"
        end = labels[1].start() - 1
        if any(right.start() - left.end() < 3 for left, right in pairwise(labels)):
            return "search_format"
        text, tail = text[len("[1 ok]\n") : end], text[end:]
    if len(text) < _MIN_SEARCH_CHARS:
        return "search_short"
    # 只有文件路径以非数字开头，行内的冒号、空格和看似路径的源码均不参与分段。
    blocks = tuple(re.split(r"\n(?=[^0-9])", text))
    if not 2 <= len(blocks) <= 8:
        return "search_files"
    paths: list[str] = []
    cards: list[str] = []
    for block in blocks:
        header, *rows = block.split("\n")
        path, separator, single = header.partition(":")
        if (
            not separator
            or (paths and path <= paths[-1])
            or (bool(rows) if single else len(rows) < 2)
        ):
            return "search_format"
        if not _allowed(path) or not is_public_source(path) or _is_test(path):
            return "search_scope"
        hits = _match_lines([single] if single else rows)
        if not hits:
            return "search_format"
        paths.append(path)
        cards.append(f"{path} 命中 {','.join(hits)}")
    return SearchSelection(tuple(paths), cards, blocks, tail)
