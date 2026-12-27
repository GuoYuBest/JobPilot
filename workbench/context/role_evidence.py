"""独占定位实验。由宿主固定候选边界，模型只选编号，跨角色重新解析当前定义。"""

import re
from collections.abc import Iterable
from hashlib import sha256
from pathlib import Path
from time import perf_counter

from workbench.agents import ROUTABLE_ROLES, Role
from workbench.logger import get_request_id, is_request_tracked, log_event
from workbench.models.query_features import extract_features, select_candidates
from workbench.retrieval.code_index import Symbol
from workbench.retrieval.code_search import (
    _IDENTIFIER,
    build_candidate_cards,
    matches_symbol,
    symbol_scores,
)
from workbench.retrieval.index import SourceIndex
from workbench.retrieval.project_ranking import _scope
from workbench.retrieval.query import SOURCE_PATH
from workbench.retrieval.search import rank_file_candidates
from workbench.tools.evidence_scope import EvidenceScope
from workbench.tools.retrieval_scope import (
    SourceEvidence,
    _public_task,
    _runtime_task,
    _with_source,
    is_public_source,
    load_sources,
    resolve_discovery_query,
)
from workbench.tools.tool_plan import preferred_symbols
from workbench.tools.tool_scope import source_scope
from workbench.workflow.intent.task_state import MonitoringInterruptedError
from workbench.workflow.task_store import check_cancellation


def _guard_selection(request_id: str) -> None:
    if not is_request_tracked(request_id):
        raise MonitoringInterruptedError("独占定位监测中断")
    check_cancellation(request_id)


def _candidates(index: SourceIndex, primary: list[Symbol], task: str) -> list[tuple[str, Symbol]]:
    candidates = [("definition", s) for s in primary]
    dependencies = sorted({name for s in primary for name in s.refs if name in index.symbols})
    targets = {s.name for s in primary}
    bases = {base for name in targets for base in index.direct_bases.get(name, ())}
    seen = targets.copy()
    related = index.related(primary, 16, task)
    links = [(index.symbols[k], "base" if k in bases else "dependency") for k in dependencies[:4]]
    for symbol, kind in links + related:
        if symbol.name not in seen and len(symbol.name) <= 150:
            # 只细分已入围的普通引用，保留直接调用、接口和测试的原有分类。
            if kind == "reference" and any(owner in targets for owner, _ in symbol.member_lines):
                kind = "member"
            candidates.append((kind, symbol))
            seen.add(symbol.name)
        if len(candidates) == 16:
            break
    return candidates


def _verify_snapshot(root: Path, sources: dict[str, str]) -> None:
    with source_scope():
        if sources != load_sources(root, include_frontend=False):
            raise ValueError("定位期间代码快照发生变化")


def _target_paths(scope: EvidenceScope) -> tuple[str, ...]:
    """只有受信评测入口传入冻结范围。普通单文件定位仍执行原有发现检查。"""
    paths = scope.production_paths
    if not paths:
        query = resolve_discovery_query(scope.root, scope.prompt)
        if scope.reference_path or not query or len(query[1]) != 1:
            raise ValueError("无法确认唯一公开目标")
        return tuple(query[1])
    if (
        _public_task.get() is not None
        or not scope.change_request.endswith(" 生产改动限于 " + "、".join(paths) + "。")
        or tuple(p for p in SOURCE_PATH.findall(scope.change_request) if "/" in p) != paths
        or len(set(paths)) != len(paths)
        or any(not is_public_source(p, include_frontend=False) for p in paths)
    ):
        raise ValueError("独占定位范围与公开题面不符")
    if reference := scope.reference_path:
        if len(paths) != 1 or Path(reference).parent != Path(paths[0]).parent:
            raise ValueError("新建目标缺少同包参考文件")
        if not scope.primary:
            try:
                (scope.root / paths[0]).lstat()
            except FileNotFoundError:
                pass
            else:
                raise ValueError("新建目标已存在")
        return (reference,)
    return paths


def _file_pool(
    scope: EvidenceScope, path: str, index: SourceIndex
) -> tuple[str, list[Symbol], set[str]]:
    task = scope.change_request
    definitions = [s for k, s in index.local_python.items() if k.partition(":")[0] == path]
    query = task
    if scope.production_paths:
        # 排序只接受一个路径。模块前缀仅在所属文件还原；禁止修改的对象不算点名。
        query = SOURCE_PATH.sub(" ", task).replace(Path(path).stem + ".", "")
        query = re.sub(r"暂不修改[^。；，]*", " ", query) + " " + path
    pool = rank_file_candidates(query, definitions)
    names = set(_IDENTIFIER.findall(query))
    named = {s.name for s in definitions if matches_symbol(s.name, names)}
    if not pool or not named.issubset(s.name for s in pool):
        raise ValueError("混合检索没有可核实的候选")
    if scope.production_paths:
        if scope.reference_path:
            focus = "定位该文件中与新模块对应的现有请求体读取和 JSON 解析定义"
        else:
            if not named:
                raise ValueError("无法核实文件中的点名目标")
            focus = "定位该文件中的已有定义 " + "、".join(
                sorted(n.partition(":")[2] for n in named)
            )
        task = f"{path} {focus}。原需求：{task}"
    return task, pool, named


def _select(
    scope: EvidenceScope, paths: tuple[str, ...], index: SourceIndex, sources: dict[str, str]
) -> None:
    from .code_map import select_role_evidence

    if scope.attempted:
        raise ValueError("本轮定位已尝试")
    scope.attempted = True
    started = perf_counter()
    task = scope.change_request
    request_id = get_request_id()
    _guard_selection(request_id)
    pools = []
    for path in paths:
        pools.append(_file_pool(scope, path, index))
        _guard_selection(request_id)
    terms: tuple[str, ...] = ()
    if scope.force_gemma:
        try:
            terms = extract_features(task, for_code=True)
        finally:
            _guard_selection(request_id)
    primary: list[Symbol] = []
    for target, pool, named in pools:
        if terms:
            # 扩展词只影响同一池内的顺序，不参与原题点名校验。
            scores = symbol_scores(" ".join(terms), pool)
            pool = sorted(pool, key=lambda symbol: -scores[symbol.name])
        ids = select_candidates(target, build_candidate_cards(pool), for_definitions=True)
        _guard_selection(request_id)
        if (
            not 1 <= len(ids) <= 3
            or any(type(i) is not int or not 1 <= i <= len(pool) for i in ids)
            or len(set(ids)) != len(ids)
            or (named and {pool[i - 1].name for i in ids} != named)
        ):
            raise ValueError("主定义与点名目标不符")
        primary.extend(index.symbols[pool[i - 1].name] for i in ids)
    candidates = _candidates(index, primary, task)
    _guard_selection(request_id)
    choices = select_role_evidence(task, candidates)
    _guard_selection(request_id)
    if set(choices) != set(ROUTABLE_ROLES):
        raise ValueError("角色选材不完整")
    _verify_snapshot(scope.root, sources)
    if scope.reference_path:
        _target_paths(scope)
    log_event(
        "retrieval.code_selected",
        "本机已选择角色代码坐标",
        elapsed_ms=(perf_counter() - started) * 1000,
    )
    _guard_selection(request_id)
    scope.choices = {
        role: tuple(candidates[i - 1][1].name for i in indexes) for role, indexes in choices.items()
    }
    scope.primary = tuple(s.name for s in primary)
    scope.candidates = frozenset(s.name for _, s in candidates)


def _handoff(
    scope: EvidenceScope,
    index: SourceIndex,
    sources: dict[str, str],
    requested: frozenset[str],
) -> list[str]:
    """交接仅用于核对本轮已定位的关系。不能以交接文本、旧行号或两跳推断打开文件。"""
    if not requested:
        return []
    primary = [index.symbols[key] for key in scope.primary]
    links = _candidates(index, primary, scope.change_request)
    current = scope.candidates.intersection(s.name for _, s in links)
    chosen = set(scope.primary).union(*scope.choices.values()) & current
    direct = requested & current
    # 仅关联位置本身或其同文件内的结构化交接符号可供补选。失联的旧候选不能转为同文件候选。
    paths = {key.partition(":")[0] for key in chosen | direct}
    siblings = {
        key
        for key in requested - scope.candidates
        if key in index.local_python and len(key) <= 150 and key.partition(":")[0] in paths
    }
    pending = direct - chosen
    missing = [s for _, s in links if s.name in pending]
    missing.extend(index.local_python[key] for key in sorted(siblings))
    if missing and scope.supplement is None:
        from .code_map import select_handoff_evidence

        scope.supplement = {}
        request_id = get_request_id()
        _guard_selection(request_id)
        picks = select_handoff_evidence(scope.change_request, missing[:8])
        _guard_selection(request_id)
        _verify_snapshot(scope.root, sources)
        _guard_selection(request_id)
        scope.supplement = {key: sha256(index.symbols[key].code.encode()).digest() for key in picks}
    added = {
        key
        for key, digest in (scope.supplement or {}).items()
        if key in requested
        and key in index.symbols
        and sha256(index.symbols[key].code.encode()).digest() == digest
    }
    # 同批其他项必须依附于确实入选的关联位置，不能借由彼此取得新路径。
    verified = chosen | (direct & added)
    verified_paths = {key.partition(":")[0] for key in verified}
    extra = [key for key in sorted(siblings & added) if key.partition(":")[0] in verified_paths]
    return [s.name for _, s in links if s.name in direct and s.name in verified] + extra


def role_sources(
    root: Path, role: Role, scope: EvidenceScope, locations: tuple[str, ...] = ()
) -> SourceEvidence:
    ranking = _scope.get()
    if (
        root != scope.root
        or not ranking
        or ranking.text != scope.prompt
        or ranking.mode != "gemma_code"
        or _runtime_task.get() != (root, scope.prompt, scope.change_request)
    ):
        raise ValueError("角色证据与评测请求不符")
    paths = _target_paths(scope)
    with source_scope():
        sources = load_sources(root, include_frontend=False)
    index = SourceIndex(sources)
    if not all(path in sources for path in paths) or index.errors or index.duplicates:
        raise ValueError("无法核实当前 Python 索引")
    if not scope.primary:
        _select(scope, paths, index, sources)
    keys = dict.fromkeys((*scope.primary, *scope.choices[role]))
    if not keys.keys() <= index.symbols.keys():
        raise ValueError("选定的代码坐标已失效")
    requested = preferred_symbols(locations).difference(keys)
    extras = _handoff(scope, index, sources, requested)
    keys.update(dict.fromkeys(extras[:3]))
    return collect_evidence(keys, index, sources, primary_count=len(scope.primary))


def collect_evidence(
    keys: Iterable[str], index: SourceIndex, sources: dict[str, str], *, primary_count: int = 1
) -> SourceEvidence:
    """仅从已冻结的公开源码快照按选择顺序还原定义，不打开新文件。"""
    lines: dict[str, list[str]] = {}
    selected = tuple(_with_source(index.symbols[k], lines, sources) for k in keys)
    prefix = "首项" if primary_count == 1 else f"前{primary_count}项"
    return SourceEvidence(
        summary=f"【Gemma 定位】{prefix}为主定义，以下为本角色可补读坐标，非完整清单。",
        excerpts=selected,
        snapshots={p: sha256("\n".join(rows).encode()).hexdigest() for p, rows in lines.items()},
    )
