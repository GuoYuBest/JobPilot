"""一次授权快照的 Python 定义与反向引用。既不打开路径，也不导入源码。"""

from collections import Counter, defaultdict

from core.roles.code_index import Symbol, parse_symbols
from core.roles.project_ranking import _words


def _is_test(path: str) -> bool:
    filename = path.rpartition("/")[2]
    return (
        "tests" in path.split("/") or filename.startswith("test_") or filename.endswith("_test.py")
    )


def is_test_case(item: Symbol) -> bool:
    """测试文件中的辅助函数提供线索，不能当作已定位用例。"""
    return item.name.partition(":")[2].rsplit(".", 1)[-1].startswith("test_")


class SourceIndex:
    """限调用方提供的内存快照。解析失败与重复定义单列，防止误报完整。"""

    def __init__(self, sources: dict[str, str]) -> None:
        self.symbols: dict[str, Symbol] = {}
        self.duplicates: set[str] = set()
        self.definitions: list[Symbol] = []
        self._tests: set[str] = set()
        errors = []
        for path, text in sorted(sources.items()):
            duplicates: set[str] = set()
            try:
                parsed = parse_symbols(path, text, duplicates=duplicates)
            except (SyntaxError, ValueError, RecursionError, OverflowError):
                errors.append(path)
                continue
            self.symbols.update(parsed)
            if _is_test(path):
                self._tests.update(parsed)
            else:
                self.definitions.extend(parsed.values())
                self.duplicates.update(duplicates)
        self.errors = tuple(errors)
        self.terms = [_words(item.name + "\n" + item.code) for item in self.definitions]
        self._incoming: dict[str, list[Symbol]] = defaultdict(list)
        for item in self.symbols.values():
            for target in item.refs:
                if target in self.symbols:
                    self._incoming[target].append(item)

    def related(
        self, selected: list[Symbol], limit: int, task: str = ""
    ) -> list[tuple[Symbol, str]]:
        """按目标顺序取一跳调用方、测试与静态引用。有限预算优先保留不同类型。"""
        if limit <= 0:
            return []
        targets = {item.name for item in selected}
        seen = targets.copy()
        groups: dict[str, list[Symbol]] = {"caller": [], "test": [], "reference": []}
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
                else:
                    groups["reference"].append(item)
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
