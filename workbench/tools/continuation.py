"""单次角色内的续读登记。只保留原选择项、摘要和行号，读取仍由沙箱重新授权。"""

import re
import secrets
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, model_validator

from .tool_scope import ToolError

_ID = r"@more-[0-9a-f]{16}"
_LINE = r"[1-9][0-9]{0,9}"
_SELECTOR = re.compile(rf"({_ID})(?::({_LINE})-({_LINE}))?")
_MAX_OPEN = 128
_MAX_REQUESTS = 64
_MAX_PAGES = 8
_MAX_CHARS = 64_000


class ReadFollowup(BaseModel):
    """每个已发编号只计下一批搜读的一种结果，不持久化编号、查询或路径。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)
    confirmed: NonNegativeInt
    resumed: NonNegativeInt
    overlap: NonNegativeInt
    same_file: NonNegativeInt
    search: NonNegativeInt
    other: NonNegativeInt
    failed: NonNegativeInt
    no_read: NonNegativeInt


class Ticket(BaseModel):
    """只给当前角色的单次选择器，起止行均包含在内。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)
    id: str = Field(pattern=rf"^{_ID}$")
    start: int = Field(ge=1, le=512 * 1024)
    end: int = Field(ge=1, le=512 * 1024)

    @model_validator(mode="after")
    def _check_order(self) -> Self:
        if self.end < self.start:
            raise ValueError("续读区间倒序")
        return self


@dataclass(slots=True, repr=False)
class _Chain:
    root: Path
    item: str
    snapshot: str
    pages: int = 0
    chars: int = 0

    @property
    def is_exhausted(self) -> bool:
        return self.pages >= _MAX_PAGES or self.chars >= _MAX_CHARS


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class Pending:
    """按对象身份签收。复制或自行构造相同字段不能完成另一请求。"""

    item: str
    snapshot: str
    start: int
    end: int
    whole: bool


class Continuations:
    def __init__(self) -> None:
        self._lock = Lock()
        self._open: dict[str, tuple[_Chain, Ticket]] = {}
        self._pending: dict[Pending, tuple[_Chain, Ticket]] = {}
        self._awaiting: dict[Path, list[tuple[str, Ticket]]] = {}
        self._followups: Counter[str] = Counter()
        self._unconfirmed: set[str] = set()
        self._requests = 0
        self._closed = False

    def _issue(self, chain: _Chain, start: int, end: int) -> Ticket:
        ticket = Ticket(id="@more-" + secrets.token_hex(8), start=start, end=end)
        self._open[ticket.id] = chain, ticket
        self._awaiting.setdefault(chain.root, []).append((chain.item, ticket))
        self._followups["no_read"] += 1
        self._unconfirmed.add(ticket.id)
        return ticket

    def register(self, root: Path, item: str, snapshot: str, start: int, end: int) -> Ticket | None:
        """仅由宿主使用已核验的原请求和沙箱摘要登记一段缺口。"""
        if (
            not item.strip()
            or len(item) > 512
            or any(c in item for c in "\r\n\0")
            or not re.fullmatch("[0-9a-f]{64}", snapshot)
        ):
            raise ValueError("续读原查询或快照摘要无效")
        with self._lock:
            if (
                self._closed
                or self._requests >= _MAX_REQUESTS
                or len(self._open) + len(self._pending) >= _MAX_OPEN
            ):
                return None
            return self._issue(_Chain(root, item, snapshot), start, end)

    def reserve(self, root: Path, selector: str) -> Pending:
        """先校验范围，再原子占用整张票，避免并发请求重读重叠部分。"""
        match = _SELECTOR.fullmatch(selector) if isinstance(selector, str) else None
        if not match:
            raise ToolError("invalid_arguments", "续读格式应为原编号或原编号:起行-末行。")
        key, first, last = match.groups()
        with self._lock:
            entry = self._open.get(key)
            if not entry or entry[0].root != root:
                raise ToolError("invalid_arguments", "续读编号已失效，请重新核实缺失范围。")
            chain, ticket = entry
            start, end = (int(first), int(last)) if first else (ticket.start, ticket.end)
            if not ticket.start <= start <= end <= ticket.end:
                raise ToolError(
                    "invalid_arguments",
                    f"行号须在 {ticket.start}-{ticket.end} 内。需要整段时只传原编号。",
                )
            if self._requests >= _MAX_REQUESTS or chain.is_exhausted:
                raise ToolError("invalid_arguments", "续读已达上限，请缩小查询范围。")
            self._requests += 1
            chain.pages += 1
            pending = Pending(
                chain.item, chain.snapshot, start, end, (start, end) == (ticket.start, ticket.end)
            )
            self._pending[pending] = self._open.pop(key)
            return pending

    def finish(
        self,
        pending: Pending,
        *,
        success: bool,
        missing: tuple[int, int] | None = None,
        returned_chars: int = 0,
    ) -> list[Ticket]:
        """扣除实际展示的行，合并相邻缺口。失败和无进展均不再派生编号。"""
        with self._lock:
            entry = self._pending.pop(pending, None)
            if not entry or success is not True:
                return []
            chain, ticket = entry
            if type(returned_chars) is not int or returned_chars < 0:
                raise ValueError("续读长度无效")
            chain.chars += returned_chars
            if self._requests >= _MAX_REQUESTS or chain.is_exhausted:
                return []
            start, end = pending.start, pending.end
            gaps = [(ticket.start, start - 1)]
            if missing is not None:
                a, b = missing
                if type(a) is not int or type(b) is not int or not start <= a <= b <= end:
                    raise ValueError("续读回执越界")
                if missing == (start, end):
                    return []
                gaps.append(missing)
            gaps.append((end + 1, ticket.end))
            merged: list[tuple[int, int]] = []
            for left, right in gaps:
                if left > right:
                    continue
                if merged and merged[-1][1] + 1 == left:
                    merged[-1] = merged[-1][0], right
                else:
                    merged.append((left, right))
            if len(self._open) + len(self._pending) + len(merged) > _MAX_OPEN:
                return []
            return [self._issue(chain, left, right) for left, right in merged]

    def take_prior(self, root: Path) -> list[tuple[str, Ticket]]:
        """在本批签发新编号之前取走待观察的编号，同一批内的查询彼此不可见。"""
        with self._lock:
            return self._awaiting.pop(root, [])

    def record_followups(self, outcomes: Counter[str]) -> None:
        with self._lock:
            self._followups["no_read"] -= outcomes.total()
            self._followups.update(outcomes)

    def confirm_delivery(self, tickets: Sequence[Ticket]) -> None:
        """只计原样签收且由本角色签发的编号，同批重复请求不会重复计量。"""
        with self._lock:
            for ticket in tickets:
                if ticket.id in self._unconfirmed:
                    self._unconfirmed.remove(ticket.id)
                    self._followups["confirmed"] += 1

    def followup_counts(self) -> ReadFollowup | None:
        with self._lock:
            if not self._followups:
                return None
            return ReadFollowup.model_validate(
                {key: self._followups[key] for key in ReadFollowup.model_fields}
            )

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._awaiting.clear()
            self._unconfirmed.clear()
            self._open.clear()
            self._pending.clear()


_reads: ContextVar[Continuations | None] = ContextVar("jobpilot_continuations", default=None)


def current_reads() -> Continuations | None:
    return _reads.get()


@contextmanager
def read_session() -> Iterator[Continuations]:
    reads = Continuations()
    token = _reads.set(reads)
    try:
        yield reads
    finally:
        reads.close()
        _reads.reset(token)
