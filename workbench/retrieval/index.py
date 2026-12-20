"""索引同一份授权快照中的定义、接口及调用关系。"""

import ast
from collections import Counter, defaultdict
from dataclasses import replace
from functools import cached_property

from workbench.retrieval.code_index import Symbol, parse_symbols
from workbench.retrieval.project_ranking import _words

from .python_links import PythonLinks
from .routes import RouteIndex
from .typescript import TypeScriptIndex, read_typescript


def _is_test(path: str) -> bool:
    filename = path.rpartition("/")[2]
    return (
        "tests" in path.split("/")
        or filename.startswith("test_")
        or filename.endswith(("_test.py", ".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx"))
    )


def is_test_case(item: Symbol) -> bool:
    """测试文件中的辅助函数提供线索，不能当作已定位用例。"""
    path, _, name = item.name.partition(":")
    if path.endswith((".ts", ".tsx")):
        return any(part.startswith("test_L") for part in name.split("."))
    return name.rsplit(".", 1)[-1].startswith("test_")


class SourceIndex:
    """限调用方提供的内存快照。解析失败与重复定义单列，防止误报完整。"""

    def __init__(self, sources: dict[str, str]) -> None:
        self.symbols: dict[str, Symbol] = {}
        self.duplicates: set[str] = set()
        self.definitions: list[Symbol] = []
        self._tests: set[str] = set()
        self.routes = RouteIndex()
        python = PythonLinks()
        self.unresolved: set[str] = set()
        self.uncertain: set[str] = set()
        errors: set[str] = set()
        frontend: dict[str, str] = {}

        def collect(path: str, tree: ast.Module) -> None:
            self.routes.collect(path, tree)
            python.collect(path, tree)

        for path, text in sorted(sources.items()):
            if path.endswith((".ts", ".tsx")):
                frontend[path] = text
                continue
            if not path.endswith(".py"):
                errors.add(path)
                continue
            duplicates: set[str] = set()
            try:
                parsed = parse_symbols(path, text, duplicates=duplicates, on_tree=collect)
            except (SyntaxError, ValueError, RecursionError, OverflowError):
                errors.add(path)
                continue
            self.symbols.update(parsed)
            if not _is_test(path):
                self.duplicates.update(duplicates)

        # 留住原始定义的引用。跨文件绑定和路由补出的符号只能用于定位。
        self.local_python = self.symbols.copy()
        self.routes.finish(self.symbols)
        python.finish(self.symbols)
        ts = read_typescript(frontend)
        self.symbols.update(ts.symbols)
        self.duplicates.update(self.routes.duplicates)
        self.duplicates.update(k for k in ts.duplicates if not _is_test(k.partition(":")[0]))
        self.errors = tuple(sorted(errors | ts.errors))
        self.interfaces = python.interfaces | ts.interfaces | set(self.routes.endpoints)
        self.contracts = python.contracts
        self.direct_bases = python.direct_bases
        self.requests = ts.requests
        self._connect_frontend(ts)
        for key, symbol in self.symbols.items():
            if _is_test(key.partition(":")[0]):
                self._tests.add(key)
            else:
                self.definitions.append(symbol)
        self._incoming: dict[str, list[Symbol]] = defaultdict(list)
        for item in self.symbols.values():
            for target in item.refs:
                if target in self.symbols:
                    self._incoming[target].append(item)

    @cached_property
    def terms(self) -> list[set[str]]:
        """仅词项检索需要全量分词。精确符号和路由命中直接使用已有绑定。"""
        return [
            _words("\n".join((item.name, item.code, *self.routes.endpoints.get(item.name, ()))))
            for item in self.definitions
        ]

    def _connect_frontend(self, ts: TypeScriptIndex) -> None:
        """只把可唯一确认的 HTTP 方法和路径作为调用，其他候选留给角色核实。"""
        for name, item in ts.symbols.items():
            contracts = set(item.refs & ts.interfaces)
            calls: set[str] = set()
            for method, path in ts.requests.get(name, ()):
                targets = self.routes.resolve(method, path)
                if not targets:
                    self.unresolved.add(name)
                elif method == "?" or len(targets) != 1:
                    self.uncertain.add(name)
                else:
                    calls.update(targets)
                contracts.update(targets)
            if contracts:
                self.contracts[name] = contracts
                self.symbols[name] = replace(
                    item, refs=item.refs.union(contracts), calls=item.calls.union(calls)
                )

    def interfaces_for(self, target: Symbol) -> set[str]:
        """包括声明引用的契约，以及直接使用目标的已注册端点。"""
        keys = set(self.contracts.get(target.name, ()))
        keys.update(
            s.name for s in self._incoming.get(target.name, ()) if s.name in self.routes.endpoints
        )
        return keys & self.symbols.keys()

    def related(
        self, selected: list[Symbol], limit: int, task: str = ""
    ) -> list[tuple[Symbol, str]]:
        """按目标顺序取一跳调用方、测试与静态引用。有限预算优先保留不同类型。"""
        if limit <= 0:
            return []
        targets = {item.name for item in selected}
        seen = targets.copy()
        groups: dict[str, list[Symbol]] = {
            "caller": [],
            "test": [],
            "interface": [],
            "reference": [],
            "related_test": [],
        }
        contracts = {k for selected_item in selected for k in self.interfaces_for(selected_item)}
        for target in selected:
            callers = self._incoming.get(target.name, [])
            owners = {item.name.rpartition(".")[0] for item in callers}
            for item in callers:
                if item.name in owners or item.name in seen:
                    continue
                seen.add(item.name)
                if item.name in self._tests:
                    groups["test"].append(item)
                elif targets & item.calls:
                    groups["caller"].append(item)
                elif item.name in contracts:
                    groups["interface"].append(item)
                else:
                    groups["reference"].append(item)
        for name in sorted(contracts - seen, key=lambda k: (k not in self.routes.endpoints, k)):
            groups["interface"].append(self.symbols[name])
            seen.add(name)
        # 用例经调用方、HTTP 接口或测试辅助函数间接触及目标时只能作线索。
        for parent in [*groups["caller"], *groups["interface"], *groups["test"]]:
            for probe in self._incoming.get(parent.name, ()):
                if probe.name in self._tests and probe.name not in seen and is_test_case(probe):
                    seen.add(probe.name)
                    groups["related_test"].append(probe)
        groups["test"] = _rank_tests(groups["test"], targets, task)
        rows = [
            (rank, item, kind) for kind, group in groups.items() for rank, item in enumerate(group)
        ]
        rows.sort(key=lambda row: row[0])
        return [(item, kind) for _, item, kind in rows[:limit]]


def _rank_tests(tests: list[Symbol], targets: set[str], task: str) -> list[Symbol]:
    """用例优先于辅助函数。轮流取各测试文件中最贴近任务与目标模块的用例。"""
    modules = _words(" ".join(name.partition(":")[0] for name in targets))
    query = _words(task)

    def priority(item: Symbol) -> tuple[int, int, bool]:
        path, _, qualified = item.name.partition(":")
        return (
            -len(query & _words(qualified)),
            -len(modules & _words(path)),
            not bool(targets & item.calls),
        )

    order: dict[str, tuple[bool, int]] = {}
    counts: Counter[tuple[str, bool]] = Counter()
    ranked = sorted(tests, key=priority)
    for item in ranked:
        path = item.name.partition(":")[0]
        is_helper = not is_test_case(item)
        order[item.name] = (is_helper, counts[path, is_helper])
        counts[path, is_helper] += 1
    return sorted(ranked, key=lambda item: order[item.name])
