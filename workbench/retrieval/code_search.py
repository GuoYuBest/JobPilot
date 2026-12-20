"""在已授权的候选定义中按原文、符号名和直接引用定位，不解析模型给出的路径。"""

import logging
import re
import sqlite3
import subprocess
from collections.abc import Callable, Iterable
from hashlib import sha256
from pathlib import Path
from time import perf_counter
from typing import Literal

from workbench.capture import decisions
from workbench.config.source_paths import EVALUATION_SOURCES, WORKBENCH_MODULES
from workbench.logger import log_event
from workbench.logger.retrieval_metrics import SkipReason, record_skip
from workbench.models.query_features import select_candidates
from workbench.tools.file_snapshot import read_snapshot
from workbench.tools.tool_scope import _allowed

from .code_index import Symbol, parse_symbols
from .project_ranking import (
    _NEGATIVE,
    _TARGET,
    _bm25,
    _Ranking,
    _scope,
    _SourceSnapshot,
    _words,
    capture_skip,
)
from .routes import route_mentions

_IDENTIFIER = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", re.ASCII)
_EXCLUDE = re.compile(r"(?:不看|不查|不找|不选|不追踪|不涉及|排除|无需|忽略以下|禁止)[^。；;\n]*")
_GENERIC = set("定位 实现 逻辑 找出 需要 候选 直接 函数 只找 只看 只选 相关 处理 负责 哪里".split())
_RESTRICTED = re.compile(
    r"禁|未授权|未经授权|未获授权|无权|示例|举例|假设|例如|\b(?:don['’]t|never|avoid|forbid|without)\b"
)
_READ_LIMIT = re.compile(
    r"(?:禁|不|勿|别|无权|避免|无需|未授权)(?:止|得|要|能|可|允许|可以|直接|再|\s)*"
    r"(?:(?:改动?|修改|更改|编辑|变更|删除)[^，,。；;！？!?\n]{0,20}"
    r"(?:或|和|与|并|、|以及)(?:直接|再|\s)*)?"
    r"(?:读|查阅|查看|打开|访问|扫描|检索|分析)|"
    r"\b(?:don['’]t|never|avoid|no|not|without)\s+(?:read|open|access|inspect|scan)"
)
_LIST_HEADER = re.compile(
    r"(?:禁止|严禁|请勿|不得|不要|示例|例如|举例|\b(?:exclude|skip|example|never)\b)"
    r"[^，,。；;！？!?\n:：]{0,24}[:：]"
)
# 仅忽略明确的写入限制。宾语只接受名词列表，含并列动作时保留整句限制。
_EDIT_OBJECT = (
    r"(?:任何|已有|现有|其他|其它|其余|原有)?(?:源码|源代码|代码|文件|配置|依赖|测试|文档)"
)
_EDIT_SCOPE = re.compile(
    r"(?:^|[，,。；;！？!?\n])\s*请?(?:不得|禁止|不要|不能|无需|勿|别)"
    rf"(?:改动?|修改|更改|编辑|变更|删除){_EDIT_OBJECT}(?:(?:、|和|或|与|以及){_EDIT_OBJECT})*"
    r"(?=\s*(?:[，,。；;！？!?\n]|$))"
)
_NO_EXCERPTS = re.compile(
    r"(?:不|禁|勿|别|避免|无需)[^，,。；;！？!?\n]{0,20}"
    r"(?:源码|代码|原文|正文|摘录|转发|外发|发送|上传|展示|引用|披露|附带|给出|贴出|提供)"
    r"|(?:只|仅)[^，,。；;！？!?\n]{0,12}(?:坐标|行号|路径|文件名)"
    r"|\b(?:don['’]t|no|not|never|avoid|without|only)\b.{0,40}"
    r"\b(?:source|code|snippets?|excerpts?|share|send)\b",
    re.IGNORECASE,
)
_MODULES = (
    "workbench/monitor/backend",
    "workbench/workflow/intent",
    *(f"workbench/{name}" for name in sorted(WORKBENCH_MODULES)),
)
_BUSINESS_FILES = tuple(f"workbench/evaluation/{name}" for name in sorted(EVALUATION_SOURCES))
_SOURCE = re.compile(
    r"(?<![\w./:\-])(?:(?:"
    + "|".join(map(re.escape, _MODULES))
    + r")/[A-Za-z_]\w*\.py|"
    + "|".join(map(re.escape, _BUSINESS_FILES))
    + r")(?![\w./:\-])",
    re.ASCII | re.IGNORECASE,
)
LEXICAL_CUTOFF = 0.4
_FOLLOW_UP = {"repair", "test", "review"}


def _overlap(a: Symbol, b: Symbol) -> bool:
    return (
        a.name.partition(":")[0] == b.name.partition(":")[0]
        and a.start <= b.end
        and b.start <= a.end
    )


def matches_symbol(key: str, names: set[str]) -> bool:
    qualified = key.partition(":")[2]
    return qualified in names or qualified.rsplit(".", 1)[-1] in names


def can_refine_candidates(task: str, symbols: list[Symbol], duplicates: Iterable[str] = ()) -> bool:
    """精确目标和路由由静态索引处理，不让模型删减或消歧。"""
    return candidate_block(task, symbols, duplicates) is None


def candidate_block(
    task: str, symbols: list[Symbol], duplicates: Iterable[str]
) -> Literal["route", "exact", "few"] | None:
    if route_mentions(task):
        return "route"
    text = _SOURCE.sub("", _EXCLUDE.sub("", task.replace("\\", "/")))
    names = set(_IDENTIFIER.findall(text))
    if names and (
        any(matches_symbol(item.name, names) for item in symbols)
        # 重复类的成员不会入索引，点名 Class.method 时也不能改选无关定义。
        or any(
            matches_symbol(key, names)
            or any(name.startswith(key.partition(":")[2] + ".") for name in names)
            for key in duplicates
        )
    ):
        return "exact"
    return "few" if len(symbols) < 2 else None


def symbol_scores(query: str, symbols: list[Symbol]) -> dict[str, float]:
    """按符号和文件内 BM25 评分，不含调用关系奖励。"""
    if not symbols:
        return {}
    # 保留模块名之外的限定符号和下划线，不将文件名误当成符号。
    query = _SOURCE.sub("", _EXCLUDE.sub("", query.replace("\\", "/")))
    names = {
        word for word in _IDENTIFIER.findall(query) if not word.endswith(".py") and len(word) > 1
    }
    rows = [_words(s.name.partition(":")[2] + "\n" + s.code) for s in symbols]
    terms = {w for w in (_words(query) - _GENERIC) & set().union(*rows) if "的" not in w}
    scores = _bm25(terms, rows) if 0 < len(terms) <= 256 else {}
    peak = max(scores.values(), default=1.0)
    base: dict[str, float] = {}
    base_names = {s.name.partition(":")[2].rsplit(".", 1)[-1] for s in symbols}
    for i, symbol in enumerate(symbols):
        _, _, qualified = symbol.name.partition(":")
        leaf = qualified.rsplit(".", 1)[-1]
        exact = 2.0 if qualified in names else 1.5 if leaf in names else 0.0
        identifiers = set(_IDENTIFIER.findall(symbol.code.replace(".", " ")))
        match = any("_" in word and word in identifiers for word in names - base_names)
        lexical = scores.get(i, 0.0) / peak if len(terms) >= 2 else 0.0
        base[symbol.name] = lexical + (exact or float(match))
    return base


def rank_symbols(
    query: str, symbols: list[Symbol], *, limit: int = 3, candidate_pool: bool = False
) -> list[Symbol]:
    """关键词命中提供起点，直接依赖和调用者仅在同批候选中加权。"""
    if not symbols or limit < 1:
        return []
    base = symbol_scores(query, symbols)
    # 只扩展一跳，关联奖励不累加，避免通用工具因引用多而淹没目标。
    boosted = base.copy()
    for symbol in symbols:
        for target in symbol.refs & base.keys():
            boosted[target] = max(boosted[target], base[target] + 0.6 * base[symbol.name])
            if base[symbol.name]:
                boosted[symbol.name] = max(
                    boosted[symbol.name], base[symbol.name] + 0.5 * base[target]
                )
    selected: list[Symbol] = []
    cutoff = 0.0 if candidate_pool else LEXICAL_CUTOFF * max(boosted.values())
    for symbol in sorted(symbols, key=lambda s: (-boosted[s.name], s.name)):
        if boosted[symbol.name] <= 0 or boosted[symbol.name] < cutoff:
            break
        if not any(_overlap(symbol, other) for other in selected):
            selected.append(symbol)
        if len(selected) == limit:
            break
    return selected


def _target_names(text: str) -> set[str]:
    text = text.replace("\\", "/").casefold()
    # 否定清单或限制读取的指代可能跨句，无法证明目标时放弃整个提示。
    if _READ_LIMIT.search(text) or _LIST_HEADER.search(text):
        return set()
    positive: set[str] = set()
    excluded: set[str] = set()
    for clause in re.split(r"[，,。；;！？!?\r\n]", text):
        paths = _SOURCE.findall(clause)
        if _NEGATIVE.search(clause) or _RESTRICTED.search(clause):
            excluded.update(paths)
        elif _TARGET.search(clause):
            positive.update(paths)
    wanted = positive - excluded
    return wanted if 1 <= len(wanted) <= 4 else set()


def _target_paths(root: Path, wanted: set[str]) -> list[str]:
    if not wanted or not (root / ".git").exists():
        return []
    # 路径仅来自宿主项目的 Git 清单，用户和角色不能构造打开路径。
    tracked = (
        subprocess.run(
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "ls-files",
                "-z",
                "--",
                *_MODULES,
                *_BUSINESS_FILES,
            ],
            cwd=root,
            capture_output=True,
            timeout=4,
            check=True,
        )
        .stdout.decode()
        .split("\0")
    )
    matches = [name for name in tracked if name.casefold() in wanted and _allowed(name)]
    return matches if len(matches) == len({p.casefold() for p in matches}) else []


def build_candidate_cards(pool: list[Symbol]) -> list[str]:
    """仅发送限定名、类型或形参和候选内的引用编号。"""
    cards = []
    for s in pool:
        signature = s.card.removeprefix(s.name).strip().partition(" ")[0]
        refs = [i for i, other in enumerate(pool, 1) if other.name in s.refs]
        cards.append(f"{s.name} {signature}" + (f" 引用{refs}" if refs else ""))
    return cards


type FileExpansion = Callable[[str, list[Symbol]], list[Symbol]]


def _skip_file(reason: SkipReason) -> None:
    record_skip(reason)
    capture_skip("b", reason)


def _choose_symbols(
    ranking: _Ranking,
    symbols: list[Symbol],
    fingerprint: bytes,
    digests: dict[tuple[str, str], bytes],
    snapshots: list[_SourceSnapshot],
    expand: FileExpansion | None,
) -> list[Symbol]:
    """只在首个有效快照上问一次。候选变更后退回当前快照的静态排序。"""
    if ranking.file_check is not None:
        if ranking.file_check != fingerprint:
            ranking.candidate_sources = {}
            _skip_file("file_changed")
            return []
        _skip_file("file_reuse")
        catalog = {s.name: s for s in symbols}
        return [catalog[name] for name in ranking.code_selection if name in catalog]
    ranking.file_check = fingerprint
    if ranking.has_used_candidates:
        _skip_file("file_limit")
        return []
    first = ranking.candidate_sources
    if first is not None and first != digests:
        _skip_file("file_changed")
        return []
    ranking.candidate_sources = digests
    duplicates = {key for snapshot in snapshots for key in snapshot.duplicates}
    if reason := candidate_block(ranking.text, symbols, duplicates):
        _skip_file(
            "file_exact" if reason == "exact" else "file_route" if reason == "route" else "file_few"
        )
        return []
    # 另一入口可能已执行同一文件的语义扩展，不在本轮重复尝试。
    merged = expand(ranking.text, symbols) if first is None and expand and not duplicates else []
    pool = merged or [
        s
        for s in rank_symbols(ranking.text, symbols, limit=8, candidate_pool=True)
        if len(s.name) <= 150
    ]
    if len(pool) < 2:
        _skip_file("file_few")
        return []
    cards = build_candidate_cards(pool)
    ranking.has_used_candidates = True
    previous = decisions.latest("b")
    start = perf_counter()
    try:
        ids = select_candidates(ranking.text, cards, for_definitions=bool(merged))
    except (ValueError, RuntimeError):
        ids = ()
        log_event(
            "retrieval.code_failed",
            "本机定位不可用，沿用静态检索",
            level=logging.WARNING,
            elapsed_ms=(perf_counter() - start) * 1000,
        )
    else:
        if ids:
            log_event(
                "retrieval.code_selected",
                "本机已选择代码坐标",
                elapsed_ms=(perf_counter() - start) * 1000,
            )
        else:
            log_event(
                "retrieval.code_empty",
                "本机未选出坐标，沿用静态检索",
                elapsed_ms=(perf_counter() - start) * 1000,
            )
    selected = [pool[i - 1] for i in ids]
    ranking.code_selection = tuple(s.name for s in selected)
    if (decision := decisions.latest("b")) != previous:
        decisions.mark(decision, "applied" if selected else "unused")
    return selected


def _refresh(
    name: str, raw: bytes, digest: bytes, previous: _SourceSnapshot | None
) -> _SourceSnapshot:
    if previous and digest == previous.digest:
        return previous
    duplicates: set[str] = set()
    symbols = parse_symbols(name, raw.decode("utf-8-sig"), duplicates=duplicates)
    if previous is None:
        return _SourceSnapshot(digest, symbols, duplicates)

    # 仅记本次调度中观察到的变化。首见文件没有比较依据，消失或歧义的定义不沿用。
    updated: dict[str, int] = {}
    for key, item in symbols.items():
        before = previous.symbols.get(key)
        if before is None:
            updated[key] = item.start
        elif item.code != before.code:
            line = item.start
            for old, new in zip(before.code.split("\n"), item.code.split("\n"), strict=False):
                if old != new:
                    break
                line += 1
            updated[key] = min(line, item.end)
        elif key in previous.updated:
            updated[key] = previous.updated[key] + item.start - before.start
    return _SourceSnapshot(
        digest,
        symbols,
        duplicates,
        updated,
        tuple(key for key in previous.selected if key in symbols),
    )


def _prioritize_changes(picks: list[Symbol], snapshots: list[_SourceSnapshot]) -> list[Symbol]:
    # 复用已选限定名时只取当前定义。变更本身不使未命中的任意定义进入候选。
    updated = {key for snapshot in snapshots for key in snapshot.updated}
    previous = [
        snapshot.symbols[key]
        for snapshot in snapshots
        for key in snapshot.selected
        if key in updated
    ]
    candidates = sorted([*previous, *picks], key=lambda s: s.name not in updated)
    result: list[Symbol] = []
    for item in candidates:
        if not any(_overlap(item, other) for other in result):
            result.append(item)
            if len(result) == 3:
                break
    return result


def code_guidance(
    root: Path, phase: str | None, *, expand: FileExpansion | None = None
) -> str | None:
    """只返回候选坐标。每轮角色调用都重新核实文件身份与内容。"""
    ranking = _scope.get()
    if (
        ranking is None
        or ranking.mode not in ("static", "gemma_code")
        or phase not in ("document", "task", "repair", "test", "review")
    ):
        return None
    with ranking.lock:
        ranking.source_picks = None
        pending = ranking.mode == "gemma_code" and ranking.stages.b
        already_used = ranking.has_used_candidates
        start = perf_counter()
        try:
            symbols: list[Symbol] = []
            snapshots: list[_SourceSnapshot] = []
            digests: dict[tuple[str, str], bytes] = {}
            stamp = sha256(str(root).encode())
            wanted = _target_names(ranking.text)
            for name in sorted(_target_paths(root, wanted)):
                raw = read_snapshot(root / name, 256 * 1024)
                digest = sha256(raw).digest()
                stamp.update(name.encode() + b"\0" + digest)
                key = (str(root), name)
                digests[key] = digest
                cached = _refresh(name, raw, digest, ranking.source_cache.get(key))
                ranking.source_cache[key] = cached
                snapshots.append(cached)
                symbols.extend(cached.symbols.values())
            if pending and wanted and not snapshots:
                ranking.candidate_sources = {}
                _skip_file("file_unavailable")
            selected = (
                _choose_symbols(ranking, symbols, stamp.digest(), digests, snapshots, expand)
                if pending and snapshots
                else []
            )
            pending = False
            has_changes = phase in _FOLLOW_UP and any(s.updated for s in snapshots)
            picks = selected or rank_symbols(ranking.text, symbols, limit=8 if has_changes else 3)
            if has_changes:
                picks = _prioritize_changes(picks, snapshots)
            visible = tuple(s for s in picks if len(s.name) <= 150)
            for snapshot in snapshots:
                snapshot.selected = tuple(s.name for s in visible if s.name in snapshot.symbols)
            # 仅在调度内交给受信适配器，源码不进入角色消息元数据和本机模型。
            ranking.source_picks = str(root), phase, visible
        except (
            OSError,
            ValueError,
            SyntaxError,
            RuntimeError,
            subprocess.SubprocessError,
            sqlite3.Error,
        ):
            if pending:
                ranking.candidate_sources = {}
                if already_used or not ranking.has_used_candidates:
                    _skip_file("file_unavailable")
            log_event(
                "retrieval.static_failed", "静态定位不可用，按原范围核实", level=logging.WARNING
            )
            return None
    if not visible:
        return None
    locations = "\n".join(f"{s.name} L{s.start}-{s.end}" for s in visible)
    if selected:
        return (
            "【本机定位建议】仅作线索，先用已有资料核实实现和调用方，必要证据有错漏时自行补查。\n"
            + locations
        )
    log_event("retrieval.static", "已提供静态定位候选", elapsed_ms=(perf_counter() - start) * 1000)
    return "【静态定位候选】先核实已有资料，必要证据缺失时自行补查，保留全部验收。\n" + locations


def current_source_plan(
    root: Path, phase: str | None
) -> tuple[list[tuple[Symbol, bytes]], dict[str, int]]:
    """只消费同目录、同阶段刚生成的坐标。附同文件一跳定义，调用方须再核对快照。"""
    ranking = _scope.get()
    if ranking is None:
        return [], {}
    with ranking.lock:
        current, ranking.source_picks = ranking.source_picks, None
        if (
            current is None
            or current[:2] != (str(root), phase)
            or _NO_EXCERPTS.search(_EDIT_SCOPE.sub("。", ranking.text))
        ):
            return [], {}

        def snapshot(item: Symbol) -> _SourceSnapshot:
            return ranking.source_cache[str(root), item.name.partition(":")[0]]

        def priority(item: Symbol) -> bool:
            return item.name not in snapshot(item).updated

        picks = list(current[2])
        related = [
            other
            for item in picks
            for other in snapshot(item).symbols.values()
            if (other.name in item.refs or item.name in other.refs) and len(other.name) <= 150
        ]
        if phase in _FOLLOW_UP:
            related.sort(key=priority)
        for other in related:
            if len(picks) >= 4:
                break
            if not any(_overlap(other, item) for item in picks):
                picks.append(other)
        if phase in _FOLLOW_UP:
            picks.sort(key=priority)
        changed: dict[str, int] = {}
        candidates = []
        for item in picks:
            source = snapshot(item)
            candidates.append((item, source.digest))
            if phase in _FOLLOW_UP and item.name in source.updated:
                changed[item.name] = source.updated[item.name]
        return candidates, changed


def covered_definitions(root: Path, symbol: Symbol) -> set[str]:
    """仅完整片段可用。按同一 AST 中实际存在的行区间确认覆盖，排除歧义定义。"""
    ranking = _scope.get()
    if ranking:
        with ranking.lock:
            source = ranking.source_cache.get((str(root), symbol.name.partition(":")[0]))
            if source and source.symbols.get(symbol.name) is symbol:
                return {
                    item.name
                    for item in source.symbols.values()
                    if symbol.start <= item.start and item.end <= symbol.end
                }
    return {symbol.name}
