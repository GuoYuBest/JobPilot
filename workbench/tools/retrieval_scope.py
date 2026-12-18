"""从标准工具的已跟踪源码清单提取工作台前后端快照。"""

import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
from pathlib import Path
from time import perf_counter

from workbench.agents.role_prompts import Role
from workbench.logger import log_event
from workbench.retrieval import CodeRetriever, RetrievalRequest, RetrievalResult
from workbench.retrieval.code_index import Symbol, parse_symbols
from workbench.retrieval.code_search import _SOURCE as _ROLE_SOURCE
from workbench.retrieval.code_search import _overlap
from workbench.retrieval.index import is_test_case
from workbench.retrieval.project_ranking import _scope
from workbench.retrieval.query import SOURCE_PATH, can_discover
from workbench.tools.file_snapshot import read_snapshot

from .tool_plan import _parse_location
from .tool_scope import (
    PRIVATE_KEY,
    ToolError,
    initial_test_paths,
    list_sources,
    require_source,
    source_scope,
    untracked_sources,
)

_public_task: ContextVar[tuple[Path, str, str] | None] = ContextVar("public_task", default=None)
# 固定题面中的字段类型约束，只匹配到类型名。并列的限制仍交给范围检查。
_VALUE_RULE = re.compile(
    r"(?:只|仅)接受(?:正整数|整数|浮点数|布尔值|字符串|数值)(?=[并且。，；,;\n]|$)"
)


@contextmanager
def public_task_scope(
    root: Path, prompt: str, requirement: str, paths: tuple[str, ...]
) -> Iterator[None]:
    """只由可信评测入口绑定公开题面。模板的写入和执行约束仍随原话交给角色。"""
    if (
        not requirement
        or requirement not in prompt
        or not paths
        or any(p not in prompt for p in paths)
    ):
        raise ValueError("公开检索材料与题面不一致")
    token = _public_task.set((root, prompt, "\n".join((requirement, *paths))))
    try:
        yield
    finally:
        _public_task.reset(token)


_SOURCE = re.compile(
    r"(?:(?:core|workbench)/(?:[A-Za-z_]\w*/)*|tests/test_)[A-Za-z_]\w*\.py", re.ASCII
)
_FRONTEND = re.compile(
    r"(?:core|workbench)/monitor/frontend/src/(?:[\w-]+/)*[\w.-]+\.tsx?", re.ASCII
)
_GAPS = {
    "caller": "直接调用方",
    "definition": "目标定义",
    "test": "相关测试用例",
    "interface": "接口或参数类型",
    "unique_definition": "同名或多处定义",
    "http_method": "HTTP 方法或路径歧义",
    "typescript": "前端索引不可用或文件解析失败",
    "unparsed": "未解析文件",
    "index": "索引异常",
    "truncated": "候选超出预算",
}
_DEVELOPMENT_ORDER = ("definition", "caller", "interface", "reference", "test", "related_test")
_ROLE_ORDER = {
    Role.PROJECT_MANAGER: (
        "definition",
        "caller",
        "interface",
        "test",
        "reference",
        "related_test",
    ),
    Role.BACKEND_DEVELOPER: _DEVELOPMENT_ORDER,
    Role.FRONTEND_DEVELOPER: _DEVELOPMENT_ORDER,
    Role.TEST_ENGINEER: ("definition", "test", "related_test", "caller", "interface", "reference"),
    Role.CODE_REVIEWER: ("definition", "interface", "caller", "reference", "test", "related_test"),
}


def _eligible(name: str, include_frontend: bool) -> bool:
    stem = Path(name).stem.lower()
    if (
        "hidden" in name.lower()
        or "code_cases" in stem
        or re.search(r"(?:^|[._-])swe(?:[._-]|$)", stem)
    ):
        return False
    if include_frontend and _FRONTEND.fullmatch(name):
        return True
    return bool(_SOURCE.fullmatch(name)) and (
        name.startswith("workbench/evaluation/")
        or not re.search(r"(?:^|_)eval", stem)
        or stem in {"quiz_eval", "test_quiz_eval"}
    )


def _catalog(root: Path, include_frontend: bool) -> list[str]:
    return [
        name for name in list_sources(root, tracked_only=True) if _eligible(name, include_frontend)
    ]


def _new_tests(root: Path, paths: set[str], development: tuple[str, ...]) -> dict[str, str]:
    """仅从本次新增的公开测试中核对开发交接。结果不进通用索引和排序缓存。"""
    tests: dict[str, str] = {}
    attempted: set[str] = set()
    for item in development:
        if len(attempted) == 3:
            break
        location = _parse_location(item)
        if not location or not location.symbol.rsplit(".", 1)[-1].startswith("test_"):
            continue
        name = location.path
        if (
            name not in paths
            or name in attempted
            or not name.startswith("tests/test_")
            or not _eligible(name, False)
        ):
            continue
        attempted.add(name)
        raw = read_snapshot(require_source(root, name), 256 * 1024)
        text = raw.decode("utf-8-sig")
        if not PRIVATE_KEY.search(text) and "\0" not in text:
            tests[name] = text
    return tests


def load_sources(root: Path, *, include_frontend: bool = True) -> dict[str, str]:
    """文件只来自经工具范围、Git 状态与文件身份核实后的清单。"""
    sources: dict[str, str] = {}
    size = 0
    for name in _catalog(root, include_frontend):
        raw = read_snapshot(root / name, 256 * 1024)
        size += len(raw)
        if size > 8 * 1024 * 1024 or len(sources) >= 512:
            raise ToolError("scan_limit")
        source = raw.decode("utf-8-sig")
        if not PRIVATE_KEY.search(source) and "\0" not in source:
            sources[name] = source
    return sources


def _fingerprint(root: Path, sources: dict[str, str]) -> bytes:
    digest = sha256(str(root).encode())
    for path, source in sorted(sources.items()):
        digest.update(b"\0" + path.encode() + b"\0" + sha256(source.encode()).digest())
    return digest.digest()


def _describe(
    result: RetrievalResult, budget: int, role: Role, selected: tuple[Symbol, ...] = ()
) -> str:
    frontend = sum(p.endswith((".ts", ".tsx")) for p in result.searched)
    summary = (
        f"【预检索线索】工作台与公开测试，Python {len(result.searched) - frontend} 份，"
        f"TS/TSX {frontend} 份，"
        f"状态 {result.status}。仅供核实，不改变权限。"
    )
    if result.needs_codex:
        summary += (
            "未确认：" + "、".join(_GAPS[k] for k in result.missing) + "。仅影响当前判断时补查。"
        )
    notice = "部分坐标或接口已省略。"
    rows = [summary]
    remaining = budget - len(summary) - len(notice) - 1
    omitted = False
    priorities = {symbol.name: i for i, symbol in enumerate(selected)}
    order = {name: i for i, name in enumerate(_ROLE_ORDER[role])}
    for match in sorted(
        result.matches,
        key=lambda m: (priorities.get(m.name, len(selected)), order.get(m.relation, len(order))),
    ):
        row = f"{match.relation} {match.name} L{match.line}-{match.end}"
        if match.is_interface:
            row += " [接口]"
        if len(row) + 1 > remaining:
            omitted = True
            continue
        remaining -= len(row) + 1
        rows.append(row)
        for endpoint in match.endpoints:
            if len(endpoint) + 1 <= remaining:
                rows[-1] += " " + endpoint
                remaining -= len(endpoint) + 1
            else:
                omitted = True
    if omitted:
        rows.append(notice)
    return "\n".join(rows)


def _prepare_evidence(
    result: RetrievalResult,
    sources: dict[str, str],
    budget: int,
    excerpts: list[Symbol] | None,
    role: Role,
    locations: tuple[str, ...],
    new_tests: dict[str, str],
) -> str:
    if excerpts is None or result.status not in ("found", "partial"):
        return _describe(result, budget, role)
    # 缓存只保存坐标。每个角色在当前已核实的内存快照中重新确认整段定义。
    parsed: dict[str, dict[str, Symbol]] = {}
    order = _ROLE_ORDER[role]
    priorities = {relation: index for index, relation in enumerate(order)}
    matches = sorted(
        (m for m in result.matches if m.relation in priorities),
        key=lambda m: (priorities[m.relation], m.relation == "reference" and m.is_interface),
    )
    selected: dict[str, Symbol] = {}
    for match in matches:
        path = match.name.partition(":")[0]
        if (
            match.relation in selected
            or not path.endswith(".py")
            or len(match.name) > 150
            or path not in sources
            or path not in result.searched
        ):
            continue
        if path not in parsed:
            parsed[path] = parse_symbols(path, sources[path])
        symbol = parsed[path].get(match.name)
        if symbol and (symbol.start, symbol.end) == (match.line, match.end):
            selected[match.relation] = symbol
        if len(selected) == 3:
            break
    if "definition" not in selected:
        return _describe(result, budget, role)
    snippets = list(selected.values())
    # 只在授权内存快照中解析交接符号。位置只参与排序，行号不能替代唯一的限定名。
    handed: dict[str, Symbol] = {}
    for item in locations:
        loc = _parse_location(item)
        if not loc or not loc.path.endswith(".py"):
            continue
        path = loc.path
        key = f"{path}:{loc.symbol}"
        if len(key) > 150 or key in handed:
            continue
        if path not in parsed:
            if path in new_tests:
                text = new_tests[path]
            elif path in sources and path in result.searched:
                text = sources[path]
            else:
                continue
            try:
                parsed[path] = parse_symbols(path, text)
            except (SyntaxError, ValueError, RecursionError):
                parsed[path] = {}
        symbol = parsed[path].get(key)
        if symbol and (
            path not in new_tests or (not symbol.is_python_class and is_test_case(symbol))
        ):
            handed[key] = symbol
    # 开发只从当前定义所在文件已解析的绑定补一跳依赖，绝不沿导入读取其他文件。
    if role in (Role.BACKEND_DEVELOPER, Role.FRONTEND_DEVELOPER):
        primary = selected["definition"]
        local = parsed[primary.name.partition(":")[0]]
        for dependency in local.values():
            if (
                dependency.name in primary.refs
                and len(dependency.name) <= 150
                and not any(_overlap(dependency, other) for other in snippets)
            ):
                snippets.insert(1, dependency)
                break
    # 新用例没有通用索引坐标。优先保留实际目标和交接，再按角色补充普通候选。
    ordered = sorted(handed.values(), key=lambda s: s.name.partition(":")[0] not in new_tests)
    excerpts.extend([snippets[0], *ordered, *snippets[1:3]])
    if ordered:
        return _describe(result, min(260, budget), role, tuple(ordered))
    limit = 700 if role is Role.PROJECT_MANAGER else 400
    return _describe(result, min(limit, budget), role, tuple(selected.values()))


def discover_code(
    root: Path,
    phase: str | None,
    role: Role | None,
    *,
    budget: int = 1600,
    has_candidates: bool = False,
    excerpts: list[Symbol] | None = None,
    locations: tuple[str, ...] = (),
    development: tuple[str, ...] = (),
) -> str:
    """仅由已受监测的标准工具角色调用。按调度复用坐标，重新核对可读清单与内容。"""
    ranking = _scope.get()
    if (
        ranking is None
        or ranking.mode not in ("static", "gemma_code")
        or not isinstance(role, Role)
        or phase not in ("document", "task", "test", "review", "repair")
    ):
        return ""
    public = _public_task.get()
    if public and public[:2] != (root, ranking.text):
        return ""
    task = public[2] if public else ranking.text
    probe = _VALUE_RULE.sub(" ", task) if public else task
    paths = SOURCE_PATH.findall(task.replace("\\", "/"))
    if paths:
        if not has_candidates and not all(
            _ROLE_SOURCE.fullmatch(p) or p.endswith((".ts", ".tsx")) for p in paths
        ):
            return ""
        if not can_discover(probe.replace("\\", "/"), with_paths=True):
            return ""
    elif not can_discover(task):
        return ""
    start = perf_counter()
    if phase == "document":
        locations = ()
    locations = tuple(item for item in locations[:24] if isinstance(item, str))
    development = tuple(item for item in development[:24] if item in locations)
    with ranking.lock:
        try:
            with source_scope():
                if paths:
                    approved = set(_catalog(root, True))
                    filenames = {p.rpartition("/")[2] for p in approved}
                    if any(path not in approved and path not in filenames for path in paths):
                        return "点名文件未通过工作台预检索范围核验，请按原权限核实。"
                sources = load_sources(root)
                if paths and any(
                    not any(name == p or name.endswith("/" + p) for name in sources) for p in paths
                ):
                    return "点名文件无法取得可读快照，请按原权限核实。"
                new_tests: dict[str, str] = {}
                if (
                    root not in ranking.initial_tests
                    and phase == "task"
                    and role in (Role.BACKEND_DEVELOPER, Role.FRONTEND_DEVELOPER)
                ):
                    ranking.initial_tests[root] = initial_test_paths(root)
                existing = ranking.initial_tests.get(root)
                if (
                    existing is not None
                    and development
                    and (phase, role)
                    in (("test", Role.TEST_ENGINEER), ("review", Role.CODE_REVIEWER))
                ):
                    paths_added = {
                        p
                        for p in untracked_sources(root)
                        if p.startswith("tests/test_") and p.casefold() not in existing
                    }
                    new_tests = _new_tests(root, paths_added, development)
            stamp = _fingerprint(root, sources)
            previous = ranking.discovery
            cached = previous is not None and previous[0] == stamp
            if previous and cached:
                result = previous[1]
            else:
                request = RetrievalRequest(
                    role=role.value,
                    task=task,
                    scope=tuple(sources),
                    use_gemma=(
                        ranking.mode == "gemma_code"
                        and public is None
                        and previous is None
                        and ranking.code_selection is None
                    ),
                )
                result = CodeRetriever(sources).retrieve(request)
            with source_scope():
                if not cached and _fingerprint(root, load_sources(root)) != stamp:
                    raise ToolError("snapshot_changed")
                if new_tests:
                    current = untracked_sources(root).intersection(new_tests)
                    if _new_tests(root, set(current), development) != new_tests:
                        raise ToolError("snapshot_changed")
            if new_tests:
                locations = tuple(
                    item
                    for item in locations
                    if item in development or item.partition(":")[0] not in new_tests
                )
            evidence = _prepare_evidence(
                result, sources, budget, excerpts, role, locations, new_tests
            )
            if cached:
                return evidence
            ranking.discovery = stamp, result
        except (OSError, ToolError, ValueError, RuntimeError, SyntaxError, OverflowError):
            log_event(
                "retrieval.static_failed",
                "静态定位不可用，按原范围核实",
                level=logging.WARNING,
                elapsed_ms=(perf_counter() - start) * 1000,
            )
            return "预检索未能核实当前代码，请在原权限内自行补查。"
        if result.model_failures:
            log_event(
                "retrieval.code_failed",
                "本机定位不可用，沿用静态检索",
                level=logging.WARNING,
                elapsed_ms=result.elapsed_ms,
            )
        elapsed = (perf_counter() - start) * 1000
        if result.status == "failed":
            log_event(
                "retrieval.static_failed",
                "静态定位不可用，按原范围核实",
                level=logging.WARNING,
                elapsed_ms=elapsed,
            )
        elif not result.matches:
            log_event("retrieval.no_match", "预检索未定位，需角色补查", elapsed_ms=elapsed)
        else:
            assisted = result.model_calls and not result.model_failures
            log_event(
                "retrieval.code_selected" if assisted else "retrieval.static",
                "已提供代码坐标",
                elapsed_ms=elapsed,
            )
        return evidence
