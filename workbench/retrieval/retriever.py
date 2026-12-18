"""对调用方给定的一份快照建立索引，模型只影响检索词与候选编号。"""

import re
import sqlite3
from dataclasses import replace
from functools import cache
from time import perf_counter

from workbench.models.gemma import GemmaSession
from workbench.retrieval.code_index import Symbol
from workbench.retrieval.code_search import _IDENTIFIER

from .index import SourceIndex, is_test_case
from .models import Match, RetrievalRequest, RetrievalResult, Status
from .query import named_targets
from .routes import route_mentions
from .search import search
from .selector import select_definitions

_INTERFACE = re.compile(r"接口|契约|请求体|响应体|\b(?:api|interface|schema)\b", re.I | re.ASCII)


class CodeRetriever:
    """每个实例仅服务同一份已授权文件集合。批量评测可在该集合内复用。"""

    def __init__(self, sources: dict[str, str]) -> None:
        self._scope = frozenset(sources)
        self._index = SourceIndex(sources)
        self._searched = tuple(sorted(self._scope.difference(self._index.errors)))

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

    def retrieve(self, request: RetrievalRequest) -> RetrievalResult:
        if frozenset(request.scope) != self._scope:
            raise ValueError("检索范围与已授权快照不一致")
        start = perf_counter()
        session = GemmaSession()
        status: Status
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
                selected, ambiguous = self._locate(request, session)
            except sqlite3.Error:
                status = "failed"
                missing.append("index")
            else:
                limit = request.max_results
                if len(selected) > min(3, limit):
                    missing.append("truncated")
                selected = selected[: min(3, limit)]
                items = [(s, "definition") for s in selected]
                items += self._index.related(selected, limit - len(items), request.task)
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
        )

    def _gaps(
        self, task: str, selected: list[Symbol], items: list[tuple[Symbol, str]], keys: set[str]
    ) -> list[str]:
        gaps: list[str] = []
        if any(not any(_named(s, {name}) for s in selected) for name in named_targets(task)):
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

    def _locate(
        self, request: RetrievalRequest, session: GemmaSession
    ) -> tuple[list[Symbol], bool]:
        task = request.task
        if not request.use_gemma or route_mentions(task):
            return search(self._index, task, ())

        @cache
        def lookup(terms: tuple[str, ...]) -> tuple[list[Symbol], bool]:
            """只在本次定位内复用同一组检索词的结果，不缓存模型调用或异常。"""
            return search(self._index, task, terms)

        # 唯一精确符号无须推理；同名目标由当前角色核对，不让模型消除歧义。
        names = set(_IDENTIFIER.findall(task))
        if names:
            pool, ambiguous = lookup(())
            if ambiguous or (len(pool) == 1 and _named(pool[0], names)):
                return pool, ambiguous
        try:
            terms = session.keywords(task)
        except (ValueError, RuntimeError):
            return lookup(())
        pool, ambiguous = lookup(terms)
        if not pool or ambiguous:
            return pool, ambiguous
        try:
            return select_definitions(session, task, pool), False
        except (ValueError, RuntimeError):
            return lookup(())


def _named(symbol: Symbol, names: set[str]) -> bool:
    qualified = symbol.name.partition(":")[2]
    return qualified in names or qualified.rsplit(".", 1)[-1] in names
