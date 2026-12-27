"""从标准工具的已跟踪源码清单提取工作台前后端快照。"""

import logging
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from time import perf_counter

from workbench.agents.role_prompts import Role
from workbench.capture import decisions
from workbench.logger import get_request_id, log_event
from workbench.logger.retrieval_metrics import SkipReason, record_skip
from workbench.models.gemma import GemmaSession
from workbench.models.material_selection import material_stages
from workbench.models.query_features import role_stage
from workbench.retrieval import CodeRetriever, Match, RetrievalRequest, RetrievalResult
from workbench.retrieval.code_index import Symbol
from workbench.retrieval.code_search import _SOURCE as _ROLE_SOURCE
from workbench.retrieval.code_search import _overlap
from workbench.retrieval.index import is_test_case
from workbench.retrieval.project_ranking import _scope, capture_skip
from workbench.retrieval.query import SOURCE_PATH, can_discover, read_scope_probe
from workbench.retrieval.search import hybrid_file_candidates
from workbench.tools.file_snapshot import read_snapshot

from .tool_scope import PRIVATE_KEY, ToolError, list_sources, source_scope


@dataclass(repr=False)
class _PublicTask:
    root: Path
    prompt: str
    query: str
    priorities: dict[Role, tuple[tuple[str, bytes], ...]] = field(default_factory=dict)


_public_task: ContextVar[_PublicTask | None] = ContextVar("public_task", default=None)
_runtime_task: ContextVar[tuple[Path, str, str] | None] = ContextVar("runtime_task", default=None)
# 题面中的字段类型约束，只匹配到类型名。并列的限制仍交给范围检查。
_VALUE_RULE = re.compile(
    r"(?:只|仅)接受(?:正整数|整数|浮点数|布尔值|字符串|数值)(?=[并且。，；,;\n]|$)"
)


@contextmanager
def runtime_task_scope(root: Path, prompt: str, change_request: str) -> Iterator[None]:
    """仅由可信宿主划出原文中的需求段，用于检查读限制，不替换检索任务。"""
    if (
        not change_request
        or change_request not in prompt
        or SOURCE_PATH.findall(change_request) != SOURCE_PATH.findall(prompt)
        or _public_task.get() is not None
    ):
        raise ValueError("运行策略的需求段与题面不一致")
    token = _runtime_task.set((root, prompt, change_request))
    try:
        yield
    finally:
        _runtime_task.reset(token)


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
    token = _public_task.set(_PublicTask(root, prompt, "\n".join((requirement, *paths))))
    try:
        yield
    finally:
        _public_task.reset(token)


_SOURCE = re.compile(r"(?:workbench/(?:[A-Za-z_]\w*/)*|tests/test_)[A-Za-z_]\w*\.py", re.ASCII)
_FRONTEND = re.compile(r"workbench/monitor/frontend/src/(?:[\w-]+/)*[\w.-]+\.tsx?", re.ASCII)
_INDEX_SKIPS: dict[str | None, SkipReason] = {
    "route": "index_route",
    "exact": "index_exact",
    "few": "index_few",
    "ambiguous": "index_ambiguous",
}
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
    Role.CODE_REVIEWER: _DEVELOPMENT_ORDER,
}


def is_public_source(name: str, *, include_frontend: bool = True) -> bool:
    """对已通过工具范围检查的路径排除非公开材料，不授予读取权限。"""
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
        name
        for name in list_sources(root, tracked_only=True)
        if is_public_source(name, include_frontend=include_frontend)
    ]


def resolve_discovery_query(root: Path, text: str) -> tuple[str, list[str]] | None:
    """预检索和首轮调度共用本轮原话、公开评测绑定和读取限制。"""
    public = _public_task.get()
    if public and (public.root, public.prompt) != (root, text):
        return None
    task = public.query if public else text
    paths = SOURCE_PATH.findall(task.replace("\\", "/"))
    runtime = _runtime_task.get()
    if runtime and (public or runtime[:2] != (root, text)):
        return None
    probe = runtime[2] if runtime else task
    if paths:
        probe = _VALUE_RULE.sub(" ", probe.replace("\\", "/"))
    if not public:
        probe = read_scope_probe(probe)
    if not can_discover(probe, with_paths=bool(paths)):
        return None
    return task, paths


def expand_file_candidates(task: str, symbols: list[Symbol]) -> list[Symbol]:
    """点名定位已核验 Git 来源。公开评测和非公开源码不参与语义扩展。"""
    if _public_task.get() is not None or not all(
        is_public_source(s.name.partition(":")[0], include_frontend=False) for s in symbols
    ):
        return []
    return hybrid_file_candidates(task, symbols)


def has_public_paths(root: Path, paths: list[str]) -> bool:
    """点名路径必须在当前已跟踪清单内。"""
    approved = set(_catalog(root, True))
    filenames = {p.rpartition("/")[2] for p in approved}
    return all(path in approved or path in filenames for path in paths)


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


def _with_source(item: Symbol, lines: dict[str, list[str]], sources: dict[str, str]) -> Symbol:
    path = item.name.partition(":")[0]
    if path not in lines:
        lines[path] = sources[path].replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return replace(item, code="\n".join(lines[path][item.start - 1 : item.end]))


def _file_digest(item: Symbol, sources: dict[str, str]) -> bytes:
    return sha256(sources[item.name.partition(":")[0]].encode()).digest()


def plan_code_reads(
    root: Path,
    select: Callable[[str, list[tuple[str, Symbol]]], dict[Role, tuple[int, ...]]],
) -> None:
    """只允许本次公开题面。梳理完成后缓存限定名与文件摘要，不保存源码或模型原文。"""
    public = _public_task.get()
    ranking = _scope.get()
    if (
        not public
        or not ranking
        or public.priorities
        or (root, ranking.text) != (public.root, public.prompt)
    ):
        raise ValueError("代码梳理缺少独立的公开任务")
    initial = discover_code(root, "document", Role.PROJECT_MANAGER)
    if not initial.excerpts or not ranking.discovery:
        raise ValueError("无法核实代码梳理范围")
    stamp, result, symbols = ranking.discovery
    with source_scope():
        sources = load_sources(root)
    if _fingerprint(root, sources) != stamp:
        raise ValueError("代码梳理前快照发生变化")
    relations = {m.name: m.relation for m in result.matches}
    lines: dict[str, list[str]] = {}
    candidates = [
        (relations.get(key, "dependency"), _with_source(symbols[key], lines, sources))
        for key in dict.fromkeys((*relations, *symbols))
        if key in symbols and len(key) <= 150
    ][:16]
    choices = select(public.query, candidates)
    priorities = {}
    for role, indexes in choices.items():
        if (
            not indexes
            or len(set(indexes)) != len(indexes)
            or any(type(i) is not int or not 1 <= i <= len(candidates) for i in indexes)
        ):
            raise ValueError("代码梳理编号无效")
        priorities[role] = tuple(
            (s.name, _file_digest(s, sources)) for s in (candidates[i - 1][1] for i in indexes)
        )
    public.priorities = priorities


@dataclass
class SourceEvidence:
    """单次调用内的已核准坐标和片段，坐标可移作同一片段的标题。"""

    summary: str = ""
    rows: dict[Match, str] = field(default_factory=dict)
    excerpts: tuple[Symbol, ...] = ()
    extra_case: Symbol | None = None
    snapshots: dict[str, str] = field(default_factory=dict, repr=False)
    has_role_selection: bool = False

    def render(self) -> str:
        return "\n".join((self.summary, *self.rows.values()))

    def find_match(self, symbol: Symbol) -> Match | None:
        for match in self.rows:
            if (match.name, match.line, match.end) == (symbol.name, symbol.start, symbol.end):
                return match
        return None


def _describe(
    result: RetrievalResult, budget: int, role: Role, selected: tuple[Symbol, ...] = ()
) -> SourceEvidence:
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
    if any(m.relation == "alternative" for m in result.matches):
        summary += "Gemma 建议先核实 definition，alternative 是同名备选，仍需确认。"
    notice = "部分坐标或接口已省略。"
    rows: dict[Match, str] = {}
    remaining = budget - len(summary) - len(notice) - 1
    omitted = False
    priorities = {symbol.name: i for i, symbol in enumerate(selected)}
    order = {name: i for i, name in enumerate(_ROLE_ORDER[role])}
    order["alternative"] = order["definition"]  # 保持主定义、备选的原始顺序，先于其它关联。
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
        for endpoint in match.endpoints:
            if len(endpoint) + 1 <= remaining:
                row += " " + endpoint
                remaining -= len(endpoint) + 1
            else:
                omitted = True
        rows[match] = row
    if omitted:
        summary += notice
    return SourceEvidence(summary, rows)


@dataclass
class RoleSelection:
    """仅在当前请求、当前源码指纹内共享角色编号。每次只处理本角色看得到的缺口。"""

    cards: list[tuple[str, Symbol]]
    choices: dict[Role, tuple[str, ...]] = field(default_factory=dict)
    supplements: dict[tuple[str, ...], tuple[str, ...]] = field(default_factory=dict)
    has_failed: bool = False

    def _choose_roles(
        self, task: str, static_pool: Callable[[], set[str]]
    ) -> dict[Role, tuple[str, ...]]:
        from workbench.context.code_map import select_related_evidence, select_role_evidence

        stages = material_stages()
        if not stages.e:
            shared = select_related_evidence(task, self.cards)
            return dict.fromkeys(_ROLE_ORDER, shared)
        cards = self.cards
        if not stages.d:
            # 只开 E 时不得让模型扩展静态选材。保留前端仅有坐标的候选。
            allowed = static_pool()
            cards = [(kind, s) for kind, s in cards if kind == "definition" or s.name in allowed]
        choices = select_role_evidence(task, cards)
        return {
            role: tuple(cards[i - 1][1].name for i in indexes) for role, indexes in choices.items()
        }

    def select(
        self,
        task: str,
        role: Role,
        preferred: frozenset[str],
        verify: Callable[[], None],
        static_pool: Callable[[], set[str]],
        baseline: tuple[str, ...],
    ) -> tuple[Symbol, ...] | None:
        from workbench.context.code_map import select_handoff_evidence
        from workbench.context.role_evidence import _guard_selection
        from workbench.workflow.intent.task_state import (
            TaskPersistenceError,
            UnconfirmedResultError,
        )

        stages = material_stages()
        stage = role_stage()
        if stages.d or stages.e:
            if self.has_failed:
                decisions.skip(stage, "limit")
            elif self.choices:
                decisions.skip(stage, "cache")
        if stages.f and (self.has_failed or not preferred):
            decisions.skip("f", "limit" if self.has_failed else decisions.NO_OPTIONS)
        if self.has_failed or not (stages.d or stages.e or (stages.f and preferred)):
            return None
        request_id = get_request_id()
        _guard_selection(request_id)
        primary = [s.name for kind, s in self.cards if kind == "definition"]
        symbols = {s.name: s for _, s in self.cards}
        previous = decisions.latest(stage)
        previous_f = decisions.latest("f")
        is_verified = False
        supplement: tuple[str, ...] = ()
        try:
            if (stages.d or stages.e) and not self.choices:
                choices = self._choose_roles(task, static_pool)
                _guard_selection(request_id)
                verify()
                self.choices = choices
            chosen = self.choices.get(role, baseline)
            if stages.d and not stages.e:
                # 只对共享关联应用角色顺序，避免再次静态筛选丢掉同文件依赖和交接补选。
                kinds = {item.name: kind for kind, item in self.cards}
                priority = {kind: i for i, kind in enumerate(_ROLE_ORDER[role])}
                priority["member"] = priority["reference"]
                if role in (Role.BACKEND_DEVELOPER, Role.FRONTEND_DEVELOPER):
                    priority.update(dependency=0, base=0)
                chosen = tuple(
                    sorted(chosen, key=lambda name: priority.get(kinds[name], len(priority)))
                )
            pending = preferred.difference(primary, chosen)
            missing = [s for _, s in self.cards if s.name in pending][:8]
            if stages.f and preferred and not missing:
                decisions.skip("f", decisions.NO_OPTIONS)
            if not self.choices and not missing:
                return ()
            key = tuple(s.name for s in missing)
            if stages.f and missing:
                if key in self.supplements:
                    decisions.skip("f", "cache")
                else:
                    supplement = select_handoff_evidence(task, missing)
                    _guard_selection(request_id)
                    verify()
                    self.supplements[key] = supplement
            is_verified = True
        except (TaskPersistenceError, UnconfirmedResultError):
            raise
        except (ValueError, RuntimeError):
            self.has_failed = True
            _guard_selection(request_id)
            verify()
            log_event(
                "retrieval.code_failed", "本机角色选材失败，保留静态线索", level=logging.WARNING
            )
            return None
        finally:
            # 同次交接失败会退回静态材料，之前的角色选择也没有被采用。
            if (choice := decisions.latest(stage)) != previous:
                decisions.mark(choice, "applied" if is_verified else "unused")
            if (handoff := decisions.latest("f")) != previous_f:
                decisions.mark(handoff, "applied" if is_verified and supplement else "unused")
        extra = self.supplements.get(key, ()) if stages.f else key
        if not self.choices and not extra:
            return ()
        order = dict.fromkeys((*primary, *extra, *chosen))
        return tuple(symbols[name] for name in order if name in symbols)


def _attach_excerpts(
    evidence: SourceEvidence, snippets: list[Symbol], sources: dict[str, str], role: Role
) -> None:
    # 只从本轮复核后的内容按 Python 行号截取，不使用前一角色的正文。
    lines: dict[str, list[str]] = {}
    evidence.excerpts = tuple(_with_source(item, lines, sources) for item in snippets[:3])
    if role in (Role.TEST_ENGINEER, Role.CODE_REVIEWER):
        evidence.snapshots = {
            path: sha256("\n".join(rows).encode()).hexdigest() for path, rows in lines.items()
        }


def _prepare_evidence(
    result: RetrievalResult,
    symbols: dict[str, Symbol],
    sources: dict[str, str],
    budget: int,
    role: Role,
    preferred: frozenset[str],
    selection: RoleSelection | None,
    *,
    task: str,
    root: Path,
    stamp: bytes,
) -> SourceEvidence:
    if result.status not in ("found", "partial"):
        return _describe(result, budget, role)
    limit = min(budget, 700 if role is Role.PROJECT_MANAGER else 400)
    if selection is not None:

        def verify() -> None:
            with source_scope():
                if _fingerprint(root, load_sources(root)) != stamp:
                    raise ToolError("snapshot_changed")

        def static_pool() -> set[str]:
            allowed = {m.name for m in result.matches if m.name not in symbols}
            for current in _ROLE_ORDER:
                evidence = _static_evidence(result, symbols, sources, budget, current, frozenset())
                allowed.update(s.name for s in evidence.excerpts)
                if evidence.extra_case:
                    allowed.add(evidence.extra_case.name)
            return allowed

        stages = material_stages()
        original = None
        baseline: tuple[str, ...] = ()
        if not (stages.d or stages.e) and preferred:
            original = _static_evidence(result, symbols, sources, budget, role, frozenset())
            baseline = tuple(s.name for s in original.excerpts)
            if original.extra_case:
                baseline += (original.extra_case.name,)
            baseline += tuple(m.name for m in original.rows if m.name not in symbols)
        picks = selection.select(task, role, preferred, verify, static_pool, baseline)
        if original is not None and picks == ():
            # 仅补交接时，无缺口或明确空选都保留原材料，不再按交接位置重新排序。
            original.has_role_selection = True
            return original
        if picks is not None:
            # 未入选的交接位置不补回。TypeScript 和推断出的路由仅展示核准坐标。
            keys = {s.name for s in picks}
            visible = replace(result, matches=tuple(m for m in result.matches if m.name in keys))
            notice = "已按角色选材，非完整清单。"
            evidence = _describe(visible, limit - len(notice), role, picks)
            snippets = [symbols[s.name] for s in picks if s.name in symbols]
            _attach_excerpts(evidence, snippets, sources, role)
            if original is not None:
                evidence.extra_case = original.extra_case
            evidence.has_role_selection = True
            evidence.summary += notice
            return evidence
    return _static_evidence(result, symbols, sources, budget, role, preferred)


def _static_evidence(
    result: RetrievalResult,
    symbols: dict[str, Symbol],
    sources: dict[str, str],
    budget: int,
    role: Role,
    preferred: frozenset[str],
) -> SourceEvidence:
    limit = min(budget, 700 if role is Role.PROJECT_MANAGER else 400)
    order = _ROLE_ORDER[role]
    priorities = {relation: index for index, relation in enumerate(order)}
    # 审查同时查看直接构造与读写目标的成员操作。仅凭类型标注的引用不提升。
    targets = {m.name for m in result.matches if m.relation == "definition"}
    operations = {
        m.name
        for m in result.matches
        if role is Role.CODE_REVIEWER
        and m.relation in ("interface", "reference")
        and (item := symbols.get(m.name))
        and any(owner in targets for owner, _ in item.member_lines)
    }
    matches = sorted(
        (m for m in result.matches if m.relation in priorities),
        key=lambda m: (
            m.relation != "definition",
            m.name not in preferred,
            role is Role.CODE_REVIEWER and m.relation != "caller" and m.name not in operations,
            priorities[m.relation],
            m.relation == "reference" and m.is_interface,
        ),
    )
    selected: dict[str, Symbol] = {}
    for match in matches:
        if match.relation in selected or len(match.name) > 150:
            continue
        symbol = symbols.get(match.name)
        if symbol:
            selected[match.relation] = symbol
        if len(selected) == 3:
            break
    if "definition" not in selected:
        return _describe(result, budget, role)
    snippets = list(selected.values())
    primary = selected["definition"]
    # 保留用例，优先补上实际构造目标的测试辅助函数。分派点名的第三项不被替换。
    if (
        role is Role.TEST_ENGINEER
        and (test := selected.get("test"))
        and is_test_case(test)
        and primary.name not in test.calls
        and snippets.index(test) == 1
        and (len(snippets) < 3 or snippets[2].name not in preferred)
    ):
        for match in matches:
            if match.relation != "test" or len(match.name) > 150:
                continue
            helper = symbols.get(match.name)
            if (
                helper
                and not is_test_case(helper)
                and primary.name in helper.calls
                and not any(_overlap(helper, other) for other in snippets)
            ):
                snippets.insert(2, helper)
                break
    # 开发只从当前定义所在文件已解析的绑定补一跳依赖，绝不沿导入读取其他文件。
    is_development = role in (Role.BACKEND_DEVELOPER, Role.FRONTEND_DEVELOPER)
    if is_development:
        prefix = primary.name.partition(":")[0] + ":"
        # 直接调用优先于类型标注等引用，同类按源码顺序。点名项仍由组装器优先。
        dependency = min(
            (
                symbols[name]
                for name in primary.refs
                if name.startswith(prefix)
                and len(name) <= 150
                and name in symbols
                and not any(_overlap(symbols[name], other) for other in snippets)
            ),
            key=lambda item: (item.name not in primary.calls, item.start, item.name),
            default=None,
        )
        if dependency:
            snippets.insert(1, dependency)
    public = _public_task.get()
    cached = [
        symbols[key]
        for key, digest in (public.priorities.get(role, ()) if public else ())
        if key in symbols and _file_digest(symbols[key], sources) == digest
    ]
    if cached:
        ordered = [primary, *(s for s in snippets if s.name in preferred), *cached, *snippets]
        snippets = []
        for item in ordered:
            if not any(_overlap(item, other) for other in snippets):
                snippets.append(item)
    evidence = _describe(result, limit, role, tuple(snippets[:3]))
    _attach_excerpts(evidence, snippets, sources, role)
    # 三个主位置已占满时，只补充能看到断言的直接调用用例。仅调用不增加行为线索。
    if (
        is_development
        and len(evidence.excerpts) == 3
        and not any(is_test_case(item) for item in evidence.excerpts)
    ):
        for match in matches:
            if match.relation != "test" or len(match.name) > 150:
                continue
            case = symbols.get(match.name)
            if not case or not is_test_case(case) or primary.name not in case.calls:
                continue
            candidate = _with_source(case, {}, sources)
            if re.search(r"\bassert\b|\.assert[A-Z]\w*\(|\bpytest\.raises\(", candidate.code):
                evidence.extra_case = candidate
                break
    if public and public.priorities:
        hits = {item.name.partition(":")[0] for item in snippets[:3] if item in cached}
        log_event("retrieval.static", "核对角色代码参考", role=role, file_count=len(hits))
        if hits:
            evidence.summary += "含本角色的 Codex 梳理位置，已核对当前文件。"
    return evidence


def discover_code(
    root: Path,
    phase: str | None,
    role: Role | None,
    *,
    budget: int = 1600,
    has_candidates: bool = False,
    preferred: frozenset[str] = frozenset(),
) -> SourceEvidence:
    """仅由已受监测的标准工具角色调用。复用定位和定义前重新核对可读清单与内容。"""
    from workbench.workflow.intent.task_state import (
        MonitoringInterruptedError,
        TaskPersistenceError,
        UnconfirmedResultError,
    )

    ranking = _scope.get()
    if (
        ranking is None
        or ranking.mode not in ("static", "gemma_code")
        or not isinstance(role, Role)
        or role is Role.PILOT
        or phase not in ("document", "task", "test", "review", "repair")
    ):
        return SourceEvidence()
    assisted = ranking.mode == "gemma_code" and _public_task.get() is None
    enabled = assisted and (ranking.stages.a or ranking.stages.b)

    def skip_index(reason: SkipReason) -> None:
        record_skip(reason, role)
        if ranking.stages.a:
            capture_skip("a", reason)
        if ranking.stages.b:
            capture_skip("b", reason)

    query = resolve_discovery_query(root, ranking.text)
    if query is None:
        if enabled:
            skip_index("index_scope")
        return SourceEvidence()
    task, paths = query
    if not has_candidates and not all(
        _ROLE_SOURCE.fullmatch(p) or p.endswith((".ts", ".tsx")) for p in paths
    ):
        if enabled:
            skip_index("index_scope")
        return SourceEvidence()
    start = perf_counter()
    with ranking.lock:
        skip: SkipReason | None = "index_unavailable" if enabled else None
        session: GemmaSession | None = None
        prior_a = decisions.latest("a")
        prior_b = decisions.latest("b")
        is_verified = False
        try:
            with source_scope():
                if paths and not has_public_paths(root, paths):
                    skip = "index_scope" if enabled else None
                    return SourceEvidence("点名文件未通过工作台预检索范围核验，请按原权限核实。")
                sources = load_sources(root)
                if paths and any(
                    not any(name == p or name.endswith("/" + p) for name in sources) for p in paths
                ):
                    return SourceEvidence("点名文件无法取得可读快照，请按原权限核实。")
            stamp = _fingerprint(root, sources)
            previous = ranking.discovery
            if previous and previous[0] == stamp:
                skip = "index_reuse" if enabled else None
                return _prepare_evidence(
                    previous[1],
                    previous[2],
                    sources,
                    budget,
                    role,
                    preferred,
                    ranking.role_selection,
                    task=task,
                    root=root,
                    stamp=stamp,
                )
            first = ranking.candidate_sources
            if enabled:
                # 仅比较题面点名且经清单核准的文件。缺文件、换副本或编码变化保守走静态。
                digests = {
                    (str(root), path): sha256(sources[path].encode()).digest()
                    for path in paths
                    if path in sources
                }
                if previous or (first is not None and (not digests or first != digests)):
                    skip = "index_changed"
                    ranking.candidate_sources = {}
                elif ranking.has_used_candidates:
                    skip = "index_limit"
                else:
                    skip = None
                    ranking.candidate_sources = digests
            retriever = CodeRetriever(sources, allow_file_expansion=first is None)
            if enabled and skip is None and paths and retriever.has_named_target(task, paths):
                skip = "index_exact"
            request = RetrievalRequest.model_validate(
                {
                    "role": role.value,
                    "task": task,
                    "scope": tuple(sources),
                    "use_gemma": enabled and skip is None,
                    "expand_keywords": ranking.stages.a,
                    "select_definitions": ranking.stages.b,
                }
            )
            if request.use_gemma:
                # 异常或快照失效时不重试。仅确认未调用且快照稳定后才可交给点名定位。
                ranking.has_used_candidates = True
            session = GemmaSession()
            result = retriever.retrieve(request, session=session)
            if request.use_gemma and not result.model_calls:
                skip = (
                    "index_unavailable"
                    if result.status == "failed"
                    else _INDEX_SKIPS.get(result.static_reason, "index_static")
                )
            symbols = retriever.python_locations(result)
            if _fingerprint(root, load_sources(root)) != stamp:
                raise ToolError("snapshot_changed")
            is_verified = True
            if request.use_gemma and result.model_calls:
                if ranking.stages.a and decisions.latest("a") == prior_a:
                    decisions.skip("a", "ineligible")
                if ranking.stages.b and decisions.latest("b") == prior_b:
                    decisions.skip("b", "ineligible")
            ranking.role_selection = None
            stages = material_stages()
            if assisted and (stages.d or stages.e or stages.f):
                cards = retriever.role_candidates(result, symbols)
                if any(kind != "definition" for kind, _ in cards):
                    ranking.role_selection = RoleSelection(cards)
                else:
                    if stages.d or stages.e:
                        decisions.skip(role_stage(), decisions.NO_OPTIONS)
                    if stages.f:
                        decisions.skip("f", decisions.NO_OPTIONS)
            ranking.discovery = stamp, result, symbols
            evidence = _prepare_evidence(
                result,
                symbols,
                sources,
                budget,
                role,
                preferred,
                ranking.role_selection,
                task=task,
                root=root,
                stamp=stamp,
            )
            if request.use_gemma and not result.model_calls and result.status != "failed":
                ranking.has_used_candidates = False
        except (MonitoringInterruptedError, TaskPersistenceError, UnconfirmedResultError):
            raise
        except (OSError, ToolError, ValueError, RuntimeError, SyntaxError, OverflowError):
            if enabled and skip is None and (session is None or not session.calls):
                skip = "index_unavailable"
            log_event(
                "retrieval.static_failed",
                "静态定位不可用，按原范围核实",
                level=logging.WARNING,
                elapsed_ms=(perf_counter() - start) * 1000,
            )
            return SourceEvidence("预检索未能核实当前代码，请在原权限内自行补查。")
        finally:
            if paths and skip in ("index_unavailable", "index_scope"):
                ranking.candidate_sources = {}
            if skip:
                skip_index(skip)
            if (key := decisions.latest("b")) != prior_b:
                # 全库空选会清空主定义，同名建议须通过宿主校验并保留备选才生效。
                is_applied = (
                    is_verified
                    and not result.model_failures
                    and result.status != "failed"
                    and (
                        "unique_definition" not in result.missing
                        or any(m.relation == "alternative" for m in result.matches)
                    )
                )
                decisions.mark(key, "applied" if is_applied else "unused")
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
            has_location = result.model_calls > 0 and not result.model_failures
            log_event(
                "retrieval.code_selected" if has_location else "retrieval.static",
                "已提供代码坐标",
                elapsed_ms=elapsed,
            )
        return evidence
