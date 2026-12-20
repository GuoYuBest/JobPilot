"""对调用方给定的一份快照建立索引，模型只影响检索词与候选编号。"""

import re
import sqlite3
from collections.abc import Callable
from dataclasses import replace
from time import perf_counter

from workbench.capture import decisions
from workbench.models.gemma import GemmaSession
from workbench.retrieval.code_index import Symbol
from workbench.retrieval.code_search import can_refine_candidates, candidate_block, matches_symbol

from .index import SourceIndex, is_test_case
from .models import Match, RetrievalRequest, RetrievalResult, Status
from .query import SOURCE_PATH, named_targets
from .routes import route_mentions
from .search import hybrid_file_candidates, search
from .selector import prefer_definition, select_definitions

_INTERFACE = re.compile(r"接口|契约|请求体|响应体|\b(?:api|interface|schema)\b", re.I | re.ASCII)


class CodeRetriever:
    """每个实例仅服务同一份已授权文件集合。批量评测可在该集合内复用。"""

    def __init__(self, sources: dict[str, str], *, allow_file_expansion: bool = True) -> None:
        self._allow_file_expansion = allow_file_expansion
        self._scope = frozenset(sources)
        self._index = SourceIndex(sources)
        self._searched = tuple(sorted(self._scope.difference(self._index.errors)))

    def has_named_target(self, task: str, paths: list[str]) -> bool:
        """全库词法池可忽略单字符名，判断辅助机会时仍须核对点名文件的完整符号。"""
        prefixes = tuple(path + ":" for path in paths)
        symbols = [s for key, s in self._index.local_python.items() if key.startswith(prefixes)]
        duplicates = [key for key in self._index.duplicates if key.startswith(prefixes)]
        return candidate_block(task, symbols, duplicates) == "exact"

    def python_locations(self, result: RetrievalResult) -> dict[str, Symbol]:
        """只保留原始 Python 定义及同文件直接依赖的位置与绑定，不保留正文和文档。"""
        if result.status not in ("found", "partial") or result.searched != self._searched:
            return {}
        local = self._index.local_python
        keys: set[str] = set()
        for match in result.matches:
            item = local.get(match.name)
            if not item or (item.start, item.end) != (match.line, match.end):
                continue
            keys.add(item.name)
            if match.relation == "definition":
                prefix = item.name.partition(":")[0] + ":"
                keys.update(ref for ref in item.refs if ref.startswith(prefix))
        # 依赖按源文件内定义次序选择，避免集合的迭代顺序影响角色输入。
        return {key: replace(item, code="", card="") for key, item in local.items() if key in keys}

    def role_candidates(
        self, result: RetrievalResult, locations: dict[str, Symbol]
    ) -> list[tuple[str, Symbol]]:
        """仅为已命中的坐标和主定义的同文件依赖保留签名卡，不缓存正文或文档。"""
        if result.status not in ("found", "partial") or result.searched != self._searched:
            return []
        pool: dict[str, str] = {}
        for match in result.matches:
            item = self._index.symbols.get(match.name)
            if not item or (item.start, item.end) != (match.line, match.end):
                continue
            if item.name in self._index.duplicates or len(item.name) > 150:
                continue
            pool[item.name] = match.relation
        targets = {key for key, kind in pool.items() if kind == "definition"}
        if not targets:
            return []
        bases = {base for key in targets for base in self._index.direct_bases.get(key, ())}
        for key in locations:
            if key not in pool and len(key) <= 150 and key not in self._index.duplicates:
                pool[key] = "base" if key in bases else "dependency"
        cards = []
        for key, kind in pool.items():
            item = self._index.symbols[key]
            if kind == "reference" and any(owner in targets for owner, _ in item.member_lines):
                kind = "member"
            signature = item.card.removeprefix(key).strip().partition(" ")[0]
            cards.append((kind, replace(item, code="", card=f"{key} {signature}")))
            if len(cards) == 16:
                break
        return cards

    def retrieve(
        self,
        request: RetrievalRequest,
        *,
        on_initial: Callable[[tuple[str, ...]], None] | None = None,
        session: GemmaSession | None = None,
    ) -> RetrievalResult:
        if frozenset(request.scope) != self._scope:
            raise ValueError("检索范围与已授权快照不一致")
        start = perf_counter()
        session = session or GemmaSession()
        status: Status
        static_reason = None
        missing: list[str] = []
        items: list[tuple[Symbol, str]] = []
        if self._index.errors:
            missing.append("unparsed")
            if any(path.endswith((".ts", ".tsx")) for path in self._index.errors):
                missing.append("typescript")
        if not self._searched:
            status = "failed" if self._index.errors else "not_found"
            missing.append("definition")
        else:
            try:
                original = search(self._index, request.task, ())
                if on_initial is not None:
                    on_initial(tuple(s.name for s in original[0][:5]))
                selected, ambiguous = self._locate(request, session, original)
            except sqlite3.Error:
                status = "failed"
                missing.append("index")
            else:
                limit = request.max_results
                if len(selected) > min(3, limit):
                    missing.append("truncated")
                selected = selected[: min(3, limit)]
                alternatives: list[Symbol] = []
                if (
                    ambiguous
                    and request.use_gemma
                    and request.select_definitions
                    and not session.calls
                    and not missing
                    and all(
                        (
                            s.name in self._index.local_python
                            or s.name.partition(":")[0].endswith((".ts", ".tsx"))
                        )
                        and s.name not in self._index.requests
                        and s.name not in self._index.routes.endpoints
                        and s.name not in self._index.uncertain
                        for s in selected
                    )
                ):
                    preferred = prefer_definition(
                        session, request.task, selected, self._index.duplicates
                    )
                    if preferred:
                        alternatives = [s for s in selected if s != preferred]
                        selected = [preferred]
                if request.use_gemma and not session.calls:
                    static_reason = (
                        "ambiguous"
                        if ambiguous
                        else candidate_block(request.task, original[0], self._index.duplicates)
                    )
                items = [(s, "definition") for s in selected]
                items.extend((s, "alternative") for s in alternatives)
                reserved = {s.name for s in alternatives}
                related = self._index.related(selected, limit - len(selected), request.task)
                items += [(s, rel) for s, rel in related if s.name not in reserved][
                    : limit - len(items)
                ]
                keys = {s.name for s, _ in items}
                if selected:
                    missing.extend(self._gaps(request.task, selected, items, keys))
                if ambiguous or keys & self._index.uncertain:
                    status = "ambiguous"
                    missing.append("unique_definition" if ambiguous else "http_method")
                elif not selected:
                    status = "not_found"
                    missing.append("interface" if route_mentions(request.task) else "definition")
                else:
                    status = "partial" if missing else "found"
        return RetrievalResult(
            status,
            tuple(
                Match(
                    s.name,
                    s.start,
                    s.end,
                    rel,
                    s.name in self._index.interfaces,
                    self._index.routes.endpoints.get(s.name, ()),
                )
                for s, rel in items
            ),
            tuple(missing),
            self._searched,
            (perf_counter() - start) * 1000,
            session.calls,
            session.failures,
            session.tokens,
            session.usage_reports,
            static_reason,
        )

    def _gaps(
        self, task: str, selected: list[Symbol], items: list[tuple[Symbol, str]], keys: set[str]
    ) -> list[str]:
        gaps: list[str] = []
        if any(
            not any(matches_symbol(s.name, {name}) for s in selected)
            for name in named_targets(task)
        ):
            gaps.append("definition")
        required = {k for s in selected for k in self._index.interfaces_for(s)}
        if (
            keys & self._index.unresolved
            or required - keys
            or (_INTERFACE.search(task) and not keys & self._index.interfaces)
            or any(
                not keys.intersection(self._index.routes.resolve(*probe))
                for probe in route_mentions(task)
            )
        ):
            gaps.append("interface")
        targets = {s.name for s in selected}
        called = {k for s, rel in items if rel == "caller" for k in s.calls}
        tested = {
            k
            for s, rel in items
            if rel == "test" and is_test_case(s)
            for k in s.refs
            if k not in self._index.routes.endpoints or k in s.calls
        }
        if targets - called:
            gaps.append("caller")
        if targets - tested:
            gaps.append("test")
        return gaps

    def _file_candidates(self, task: str, pool: list[Symbol], ambiguous: bool) -> list[Symbol]:
        """仅补足单项命中或按文件顺序兜底的查询，显式符号由文件筛选器拒绝。"""
        if not pool or (len(pool) > 1 and not ambiguous) or self._index.errors:
            return []
        paths = SOURCE_PATH.findall(task.replace("\\", "/"))
        if len(paths) != 1:
            return []
        prefix = paths[0] + ":"
        if any(k.startswith(prefix) for k in self._index.duplicates) or any(
            not s.name.startswith(prefix) or s.name not in self._index.local_python for s in pool
        ):
            return []
        # 只取同一快照中的 Python 生产定义，不引入测试或路由合成项。
        symbols = [
            s
            for s in self._index.definitions
            if s.name.startswith(prefix) and s.name in self._index.local_python
        ]
        return hybrid_file_candidates(task, symbols, single=None if ambiguous else pool[0])

    def _locate(
        self, request: RetrievalRequest, session: GemmaSession, original: tuple[list[Symbol], bool]
    ) -> tuple[list[Symbol], bool]:
        task = request.task
        pool, ambiguous = original
        if (
            request.use_gemma
            and request.select_definitions
            and self._allow_file_expansion
            and (merged := self._file_candidates(task, pool, ambiguous))
        ):
            try:
                return select_definitions(session, task, merged), False
            except (ValueError, RuntimeError):
                return original
        if (
            not request.use_gemma
            or ambiguous
            or not can_refine_candidates(task, pool, self._index.duplicates)
        ):
            return original
        prior = decisions.latest("a")
        has_expanded = False
        try:
            terms = session.keywords(task) if request.expand_keywords else ()
            if terms:
                pool, ambiguous = search(self._index, task, terms)
                has_expanded = True
                if ambiguous or len(pool) < 2:
                    return pool, ambiguous
        except (ValueError, RuntimeError):
            return original
        finally:
            if (key := decisions.latest("a")) != prior:
                decisions.mark(key, "applied" if has_expanded else "unused")
        try:
            if not request.select_definitions:
                return pool, ambiguous
            return select_definitions(session, task, pool), False
        except (ValueError, RuntimeError):
            return original
