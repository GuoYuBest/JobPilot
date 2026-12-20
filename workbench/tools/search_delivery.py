"""Codex 宿主仅在已核验的只读回执上筛选。沙箱和缓存始终使用原文。"""

import logging
from collections.abc import Callable
from pathlib import Path
from time import perf_counter

from workbench.agents import Role
from workbench.capture import decisions
from workbench.logger import log_event
from workbench.logger.retrieval_metrics import SkipReason, record_skip
from workbench.models.query_features import select_candidates
from workbench.retrieval.project_ranking import _scope, capture_skip
from workbench.retrieval.query import COMPLETE_LIST

from .read_delivery import encode_read
from .retrieval_scope import _public_task, has_public_paths, resolve_discovery_query
from .search_selection import SearchSelection, parse_search
from .tool_reply import ToolBody, decode_reply
from .tool_scope import ToolError, redact_source, source_scope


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
        or not ranking.stages.c
        or _public_task.get() is not None
    ):
        return

    def skip(reason: SkipReason) -> None:
        record_skip(reason, role)
        capture_skip("c", reason)

    # 范围或清单核验中止后，只按工具名计数，不再解析同批余下的回执。
    blocked = False
    for index, (name, args) in enumerate(calls):
        if name not in ("search_code", "inspect_code"):
            continue
        if blocked:
            skip("search_batch")
            continue
        if role not in (Role.PROJECT_MANAGER, Role.BACKEND_DEVELOPER, Role.FRONTEND_DEVELOPER):
            skip("search_role")
            continue
        if ranking.has_filtered_search:
            skip("search_limit")
            continue
        original = results[index]
        if not original["success"]:
            skip("search_failed")
            continue
        if not isinstance(args, dict):
            skip("search_format")
            continue
        if any(args.get(key) for key in ("symbol", "paired", "auto_read")):
            skip("search_mode")
            continue
        body = decode_reply(name, original)
        if body.status != "ok":
            skip("search_empty" if body.status == "empty" else "search_failed")
            continue
        if body.truncated or body.gaps or body.next_reads:
            skip("search_gap")
            continue
        selection = parse_search(name, body.text, on_skip=skip)
        if selection is None:
            continue
        query = resolve_discovery_query(root, ranking.text)
        if query is None:
            skip("search_scope")
            blocked = True
            continue
        if COMPLETE_LIST.search(ranking.text):
            skip("search_all")
            blocked = True
            continue
        if redact_source(ranking.text) != ranking.text:
            skip("search_private")
            blocked = True
            continue
        task, paths = query
        start = perf_counter()
        try:
            selected = None if paths else frozenset(selection.paths)
            with source_scope(selected=selected):
                blocked = not has_public_paths(root, [*paths, *selection.paths])
        except (OSError, ToolError, ValueError, RuntimeError):
            log_event(
                "retrieval.search_unavailable", "检索清单不可用，保留原回执", level=logging.WARNING
            )
            blocked = True
        finally:
            guard()
        if blocked:
            skip("search_scope")
            continue
        with ranking.lock:
            if ranking.has_filtered_search:
                skip("search_limit")
                continue
            ranking.has_filtered_search = True
        previous = decisions.latest("c")
        try:
            try:
                reply = _select_reply(name, task, selection, body, role, start)
            finally:
                # 模型超时也不能掩盖请求取消、监测中断或角色超时。
                guard()
        except BaseException:
            if (key := decisions.latest("c")) != previous:
                decisions.mark(key, "rejected")
            raise
        if reply is not None:
            results[index] = reply
        if (key := decisions.latest("c")) != previous:
            decisions.mark(key, "applied" if reply is not None else "unused")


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
