"""Codex 宿主仅在已核验的只读回执上筛选。沙箱和缓存始终使用原文。"""

import logging
import re
from collections.abc import Callable
from pathlib import Path
from time import perf_counter

from workbench.agents import Role
from workbench.logger import log_event
from workbench.models.query_features import select_candidates
from workbench.retrieval.project_ranking import _scope

from .read_delivery import encode_read
from .retrieval_scope import _public_task, has_public_paths, resolve_discovery_query
from .search_selection import SearchSelection, parse_search
from .tool_reply import ToolBody, decode_reply
from .tool_scope import ToolError, redact_source, source_scope

_COMPLETE = re.compile(
    r"所有|全部|完整|全量|全数|逐|每|穷举|列全|找全|一览|无遗漏|"
    r"\b(all|each|every|complete|exhaustive|full)\b",
    re.I,
)


def filter_search_results(
    root: Path,
    role: Role,
    calls: list[tuple[str, object]],
    results: list[dict[str, object]],
    guard: Callable[[], None],
) -> None:
    """最多替换本批中的一个列表项。不修改共享回执，重查仍走原沙箱校验。"""
    ranking = _scope.get()
    if (
        ranking is None
        or ranking.mode != "gemma_code"
        or ranking.has_filtered_search
        or _public_task.get() is not None
        or role not in (Role.PROJECT_MANAGER, Role.BACKEND_DEVELOPER, Role.FRONTEND_DEVELOPER)
    ):
        return
    for index, (name, args) in enumerate(calls):
        original = results[index]
        if (
            name not in ("search_code", "inspect_code")
            or not original["success"]
            or not isinstance(args, dict)
            or any(args.get(key) for key in ("symbol", "paired", "auto_read"))
        ):
            continue
        body = decode_reply(name, original)
        if body.status != "ok" or body.truncated or body.gaps or body.next_reads:
            continue
        selection = parse_search(name, body.text)
        if selection is None:
            continue
        query = resolve_discovery_query(root, ranking.text)
        if (
            query is None
            or _COMPLETE.search(ranking.text)
            or redact_source(ranking.text) != ranking.text
        ):
            return
        task, paths = query
        start = perf_counter()
        try:
            selected = None if paths else frozenset(selection.paths)
            with source_scope(selected=selected):
                if not has_public_paths(root, [*paths, *selection.paths]):
                    return
        except (OSError, ToolError, ValueError, RuntimeError):
            log_event(
                "retrieval.search_unavailable", "检索清单不可用，保留原回执", level=logging.WARNING
            )
            return
        finally:
            guard()
        with ranking.lock:
            if ranking.has_filtered_search:
                return
            ranking.has_filtered_search = True
        try:
            reply = _select_reply(name, task, selection, body, role, start)
        finally:
            # 模型超时也不能掩盖请求取消、监测中断或角色超时。
            guard()
        if reply is not None:
            results[index] = reply
        return


def _select_reply(
    name: str, task: str, selection: SearchSelection, body: ToolBody, role: Role, start: float
) -> dict[str, object] | None:
    try:
        picks = select_candidates(task, selection.cards, for_search=True)
    except (ValueError, RuntimeError):
        log_event(
            "retrieval.search_failed",
            "本机筛选不可用，保留原回执",
            level=logging.WARNING,
            role=role,
            elapsed_ms=(perf_counter() - start) * 1000,
        )
        return None
    elapsed = (perf_counter() - start) * 1000
    if rendered := selection.render(picks):
        text, gap = rendered
        filtered = body.model_copy(update={"text": text, "truncated": True})
        reply = encode_read(filtered, [gap], [])
        # 连同缺口说明和 JSON 封装至少省下 1000 字符，才值得承担补读风险。
        checked = decode_reply(name, reply)
        if (
            len(body.model_dump_json(exclude_none=True))
            - len(checked.model_dump_json(exclude_none=True))
            >= 1000
        ):
            log_event(
                "retrieval.search_selected",
                "已筛选长搜索结果",
                role=role,
                elapsed_ms=elapsed,
                file_count=len(picks),
            )
            return reply
    log_event(
        "retrieval.search_kept",
        "未选出足够精简的结果，保留原回执",
        role=role,
        elapsed_ms=elapsed,
    )
    return None
