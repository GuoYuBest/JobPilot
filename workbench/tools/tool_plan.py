"""根据本轮材料给出只读补查建议，不访问仓库或调用工具。"""

import re

from pydantic import ValidationError

from workbench.workflow.intent.execution_report import CodeLocation

from .source_tools import _MAX_ITEMS
from .tool_scope import _allowed

_PREFIX = "仅缺证据时按需补查："
PLAN_LIMIT = 95


def _parse_location(item: str) -> CodeLocation | None:
    if not isinstance(item, str):
        return None
    path, _, target = item.partition(":")
    symbol, marker, line = target.partition("@")
    if marker and not re.fullmatch(r"[1-9][0-9]{0,9}", line):
        return None
    try:
        location = CodeLocation(
            path=path, symbol=symbol, line=int(line) if marker else None, interface=None
        )
    except ValidationError:
        return None
    # 仅作词法排除。读取权限、文件存在性与内容仍由工具核实。
    return location if _allowed(location.path) else None


def preferred_symbols(locations: tuple[str, ...]) -> frozenset[str]:
    """材料只能调整已有候选的优先级。行号可能已过期，按限定名匹配。"""
    return frozenset(
        f"{location.path}:{location.symbol}"
        for item in locations
        if (location := _parse_location(item)) is not None
    )


def _numbers(positions: list[int], limit: int) -> str:
    numbers = ",".join(map(str, positions[:limit]))
    # 当前材料中序号最多两位。意外的长序号也不能撑大首轮指令。
    if len(numbers) > limit * 3 - 1:
        return f"{positions[0]}等"
    return numbers + ("等" if len(positions) > limit else "")


def plan_reads(
    phase: str | None,
    locations: tuple[str, ...],
    covered: frozenset[str],
    symbols: tuple[str, ...],
    *,
    focus_ranges: dict[str, tuple[int, int]] | None = None,
    exclusive: bool = False,
) -> str:
    """跨材料从 1 编号。过滤、去重均不改变原序号，绝不将材料内容拼入指令。"""
    if phase not in ("document", "task", "repair", "test", "review"):
        return ""
    if exclusive:
        # 编号只指向最终列出的代码，绝不沿用交接编号、路径或旧行号。
        gaps = [i for i, key in enumerate(symbols, 1) if key not in covered]
        if not gaps:
            return ""
        ids = _numbers(gaps, _MAX_ITEMS)
        return _PREFIX + f"代码{ids}未完整展示。仅将必要且独立的缺口按当前坐标合并到 read_batch。"
    reads: list[int] = []
    searches: list[int] = []
    ranges: list[str] = []
    seen = set(covered)
    if phase != "document":
        for index, item in enumerate(locations, 1):
            location = _parse_location(item)
            if location is None:
                continue
            key = f"{location.path}:{location.symbol}"
            if key in seen:
                continue
            seen.add(key)
            if location.path.endswith(".py") or location.line is not None:
                reads.append(index)
                # 范围只来自本轮核准的源码片段，不使用交接中的历史行号。
                if focus_ranges and key in focus_ranges and key in symbols:
                    start, end = focus_ranges[key]
                    if type(start) is int and type(end) is int and 1 <= start <= end:
                        ranges.append(f"{index}优先L{start}-{end}。")
            else:
                searches.append(index)

    if reads and searches:
        hint = (
            f"inspect_code读{_numbers(reads, _MAX_ITEMS - 1)}，"
            f"非Python无行号{_numbers(searches, _MAX_ITEMS)}按符号搜。"
        )
        if len(reads) >= _MAX_ITEMS or len(searches) > _MAX_ITEMS:
            hint += "每批读≤7搜≤8。"
    elif reads:
        hint = f"read_batch读{_numbers(reads, _MAX_ITEMS)}，兼搜改用inspect_code。"
        if len(reads) >= _MAX_ITEMS:
            hint += "仅读≤8，兼搜≤7，超限分批。"
    elif searches:
        hint = f"非Python无行号{_numbers(searches, _MAX_ITEMS)}用search_code按符号搜。"
        if len(searches) > _MAX_ITEMS:
            hint += "每批≤8。"
    elif any(key not in seen and _parse_location(key) for key in symbols):
        if phase == "document":
            hint = (
                "候选有省略不等于影响不明。范围不清时一次inspect_code合查目标和调用方，"
                "仅缺原文用read_batch。"
            )
        else:
            hint = "候选按坐标用read_batch，兼搜用inspect_code，仅搜用search_code。"
    else:
        return ""
    plan = _PREFIX + hint
    for window in ranges:
        if len(plan) + len(window) <= PLAN_LIMIT:
            plan += window
    return plan if len(plan) <= PLAN_LIMIT else ""
