"""分段读取的缺口。只从工具已核实的选段计算坐标，正文中的标签没有控制含义。"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .tool_scope import redact_source


class Page(BaseModel):
    """文件坐标均为闭区间。检索段只提供结果行序号，不用于续读。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)
    section: int = Field(ge=1, le=8)
    first_line: int
    last_line: int
    missing_start: int
    missing_end: int
    total_chars: int = Field(ge=1, le=8 * 1024 * 1024)
    returned_chars: int = Field(ge=0, le=8000)
    reason: Literal["file", "batch", "search", "line"]
    snapshot: str = Field(pattern=r"^(?:[0-9a-f]{64})?$")

    @model_validator(mode="after")
    def _check_bounds(self) -> Self:
        if (
            not 1 <= self.first_line <= self.missing_start <= self.missing_end <= self.last_line
            or self.last_line > 512 * 1024
            or self.returned_chars >= self.total_chars
            or (self.reason == "search") != (self.snapshot == "")
        ):
            raise ValueError("缺口与选段不一致")
        return self


_pages: ContextVar[list[Page] | None] = ContextVar("read_pages", default=None)


@contextmanager
def capture_pages() -> Iterator[list[Page]]:
    pages: list[Page] = []
    token = _pages.set(pages)
    try:
        yield pages
    finally:
        _pages.reset(token)


def _record(page: Page) -> None:
    if (pages := _pages.get()) is not None:
        pages.append(page)


def truncate_search(text: str, section: int, budget: int) -> str:
    """检索跨文件且可能有分组标题，只展示完整前缀，提示缩小范围。"""
    hint = "… 请缩小搜索范围"
    rows, _ = _edge(iter(text[:budget].split("\n")[:-1]), budget - len(hint))
    prefix = "\n".join(rows)
    _record(
        Page(
            section=section,
            first_line=1,
            last_line=text.count("\n") + 1,
            missing_start=1 + len(rows),
            missing_end=text.count("\n") + 1,
            total_chars=len(text),
            returned_chars=len(prefix),
            reason="search",
            snapshot="",
        )
    )
    return redact_source(prefix) + "\n" + hint if prefix else hint


def _edge(rows: Iterator[str], budget: int) -> tuple[list[str], int]:
    selected = []
    for row in rows:
        # 同时限制脱敏前后长度，保证不会切开凭据行，或让短替换行消耗负预算。
        cost = max(len(row), len(redact_source(row)) if len(row) < len("[redacted]") else 0) + 1
        if cost > budget:
            break
        selected.append(row)
        budget -= cost
    return selected, budget


def truncate_file(
    text: str,
    section: int,
    budget: int,
    *,
    first_line: int,
    snapshot: str,
    full_budget: int,
    has_heading: bool,
    numbered: bool,
) -> str:
    """在单段预算内优先保留第一行及尾部。每次只产生一个连续缺口。"""
    heading, body = ("", text)
    if has_heading:
        title, _, body = text.partition("\n")
        heading = title + "\n"
    body = body.removesuffix("\n")
    last = first_line + body.count("\n")
    too_long = "，单行过长，无法续读"
    room = max(0, budget - len(heading) - len(f"… 省略 L{last}-{last}{too_long}\n"))
    if room == 0:
        heading = ""
    # 每侧最多检查一个窗口，丢弃切在窗口边界的不完整行。
    head = body[:room].split("\n")[:-1]
    tail = body[-room:].split("\n")[1:] if room else []
    first = len(head[0]) + 1 if head else 0
    reserve = min(room // 3, room - first) if first else room
    suffix, unused = _edge(reversed(tail), reserve)
    prefix, _ = _edge(iter(head), room - reserve + unused)
    if not prefix and not suffix and not head and "\n" in body:
        # 常规预留含最长提示，可能挤掉一条本能放下的长行。按实际省略提示再试。
        row = body.partition("\n")[0]
        available = budget - len(heading) - len(f"… 省略 L{first_line + 1}-{last}")
        prefix, _ = _edge(iter([row]), available)
    start, end = first_line + len(prefix), last - len(suffix)
    reason: Literal["file", "batch", "line"] = "file" if len(text) > full_budget else "batch"
    notice = f"… 省略 L{start}-{end}"
    # 单行尚可在独占下一批预算时完整返回，就保留续读机会。
    missing_chars = len(body) - sum(len(row) + 1 for row in (*prefix, *suffix))
    if start == end and not (numbered or has_heading):
        # 整文件原文没有编号，补读同一行时还要容纳实际行号。
        missing_chars += len(f"{start}: ")
    if start == end and missing_chars > full_budget:
        reason = "line"
        # 仅在首行用尽紧凑预算时可能没有额外的提示空间，行号和结构化原因始终保留。
        if (
            len(heading) + sum(len(row) + 1 for row in (*prefix, *suffix)) + len(notice + too_long)
            <= budget
        ):
            notice += too_long
    elif not prefix and not suffix and reason == "file":
        notice += "，请指定更小行区间"
    _record(
        Page(
            section=section,
            first_line=first_line,
            last_line=last,
            missing_start=start,
            missing_end=end,
            total_chars=len(text),
            returned_chars=len(heading) + len("\n".join([*prefix, *suffix])),
            reason=reason,
            snapshot=snapshot,
        )
    )
    return redact_source(heading + "\n".join([*prefix, notice, *reversed(suffix)]))
