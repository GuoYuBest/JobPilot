"""把已核对的沙箱缺口转换为当前角色的只读补查入口。"""

import json
from collections import Counter
from pathlib import Path
from typing import Any

from . import source_tools, tool_cache
from .continuation import Pending, Ticket, current_reads
from .read_pages import Page
from .tool_reply import NextRead, ReadGap, ToolBody, decode_reply


def classify_followups(
    root: Path,
    prior: list[tuple[str, Ticket]],
    calls: list[tuple[str, object]],
    replies: list[dict[str, object]],
) -> Counter[str]:
    """只比较成功请求的选择器，不解析返回正文，不把行号相交视作已读证明。"""
    resumed: set[str] = set()
    selections: dict[str, list[tuple[int, int]]] = {}
    fallback = "failed"
    for (name, args), reply in zip(calls, replies, strict=True):
        if reply["success"] is not True:
            continue
        if name == "search_code" and fallback == "failed":
            fallback = "search"
        if name not in ("read_batch", "inspect_code") or not isinstance(args, dict):
            continue
        fallback = "other"
        for item in args["items"]:
            if item.startswith("@more-") and name == "read_batch":
                resumed.add(item.partition(":")[0])
                continue
            path, marker, selector = source_tools._split_item(root, item)
            ranges = selections.setdefault(path, [])
            if marker == ":" and (bounds := source_tools._RANGE.fullmatch(selector)):
                ranges.append((int(bounds[1]), int(bounds[2])))

    outcomes: Counter[str] = Counter()
    for original, ticket in prior:
        path = source_tools._split_item(root, original)[0]
        if ticket.id in resumed:
            outcomes["resumed"] += 1
        elif path in selections:
            intersects = any(
                start <= ticket.end and ticket.start <= end for start, end in selections[path]
            )
            outcomes["overlap" if intersects else "same_file"] += 1
        else:
            outcomes[fallback] += 1
    return outcomes


def deliver_read(
    root: Path,
    job: dict[str, Any],
    reply: dict[str, object],
    raw_pages: list[dict[str, Any]],
    pending: Pending | None,
    key: bytes,
    count: int,
) -> dict[str, object]:
    name = job["name"]
    body = decode_reply(name, reply)
    pages = [Page.model_validate(raw) for raw in raw_pages]
    registry = current_reads()
    tickets: list[NextRead] = []
    ok = body.status != "error"
    if not ok and pages:
        raise ValueError("失败读取不能签发续读编号")
    has_blocked_line = any(page.reason == "line" for page in pages)
    if registry is not None and pending is not None:
        gap = (pages[0].missing_start, pages[0].missing_end) if pages else None
        for remaining in registry.finish(
            pending,
            success=body.status == "ok" and (not body.truncated or gap is not None),
            # 超长行仅保留为未补齐缺口。精确补读范围外仍可独立签发。
            missing=None if has_blocked_line else gap,
            returned_chars=len(body.text),
        ):
            tickets.append(NextRead(section=1, **remaining.model_dump()))
    elif registry is not None:
        for page in pages:
            if page.reason not in ("file", "batch"):
                continue
            index = page.section - 1 - int(name == "inspect_code")
            ticket = registry.register(
                root,
                job["arguments"]["items"][index],
                page.snapshot,
                page.missing_start,
                page.missing_end,
            )
            if ticket is not None:
                tickets.append(NextRead(section=page.section, **ticket.model_dump()))
    cache = tool_cache.current_cache()
    if cache is not None:
        with cache.lock:
            if ok:
                cache.record_quality(
                    key,
                    count,
                    empty=body.status == "empty",
                    truncated=body.truncated,
                    text=body.text,
                    continuation=pending is not None,
                )
            cache.record_recovery(
                count,
                reasons=tuple(p.reason for p in pages),
                original_chars=sum(p.total_chars for p in pages),
                returned_chars=sum(p.returned_chars for p in pages),
                continuation=pending is not None,
                success=ok,
                truncated=body.truncated,
                continuation_chars=len(body.text) if ok and pending else 0,
                opened=len(tickets),
                closed=int(
                    pending is not None
                    and not has_blocked_line
                    and body.status == "ok"
                    and (bool(tickets) or (pending.whole and not body.truncated))
                ),
            )
    if not pages and not tickets:
        return reply
    gaps = [
        ReadGap.model_validate(
            page.model_dump(
                exclude={"snapshot"}
                if page.reason != "search"
                else {"snapshot", "first_line", "last_line", "missing_start", "missing_end"}
            )
        )
        for page in pages
    ]
    return encode_read(body, gaps, tickets)


def encode_read(body: ToolBody, gaps: list[ReadGap], tickets: list[NextRead]) -> dict[str, object]:
    """同一缓存对象可被另一角色复用，只改本次交付的副本。"""
    data = body.model_dump(exclude_none=True)
    if gaps:
        data["gaps"] = [g.model_dump(exclude_none=True) for g in gaps]
    if tickets:
        data["next_reads"] = [t.model_dump() for t in tickets]
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return {
        "success": body.status != "error",
        "contentItems": [{"type": "inputText", "text": text}],
    }
