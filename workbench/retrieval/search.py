"""优先核对任务点名的符号，其余按当前快照中的检索词和定义打分。"""

import logging
import re
import sqlite3
from collections import Counter
from itertools import zip_longest

from workbench.logger import log_event
from workbench.retrieval.code_index import Symbol
from workbench.retrieval.code_search import (
    _EXCLUDE,
    _GENERIC,
    _IDENTIFIER,
    _SOURCE,
    LEXICAL_CUTOFF,
    _overlap,
    can_refine_candidates,
    symbol_scores,
)
from workbench.retrieval.project_ranking import _bm25, _words
from workbench.tools.tool_scope import PRIVATE_KEY, redact_source

from .index import SourceIndex, _is_test
from .query import COMPLETE_LIST, SOURCE_PATH, can_discover, named_targets
from .routes import matches_request, route_mentions

_NAMED = re.compile(
    r"(?:\b[A-Za-z_]\w*\.\w+|\b[A-Za-z]\w*_\w+)\s*(?:的?定义|的?实现|函数|方法|类|\()",
    re.ASCII,
)
_LIMIT = 8
_FILE_LIMIT = 64
_FILE_TARGET = re.compile(
    r"""(?:函数|方法|类|入口|定义|名为|定位|查找|找出|[`"'“‘「])\s*[A-Za-z_]"""
    r"|[A-Za-z_]\w*\s*(?:的\s*)?(?:定义|实现|函数|方法|类|入口|\(|[。？！?!，,]|$)",
    re.ASCII,
)


def hybrid_file_candidates(
    task: str, symbols: list[Symbol], *, single: Symbol | None = None
) -> list[Symbol]:
    """只合并同一已核准文件的两路候选。空列表表示沿用原检索。"""
    return _rank_file(task, symbols, single=single, require_both=False)


def rank_file_candidates(task: str, symbols: list[Symbol]) -> list[Symbol]:
    """仅供宿主已核准范围的实验需求。精确点名也须两路命中，空结果须停止。"""
    return _rank_file(task, symbols, single=None, require_both=True)


def _can_expand(task: str, query: str, symbols: list[Symbol]) -> bool:
    """普通辅助检索只扩展无明确目标的自然语言查询。"""
    if (
        not can_discover(task, with_paths=True)
        or not can_refine_candidates(task, symbols)
        or COMPLETE_LIST.search(query)
        or named_targets(query)
        or _FILE_TARGET.search(query)
    ):
        return False
    # 大写专名只按 AST 文档中的原词放行。代码里调用了某个名称不能证明它是业务词。
    names = set(_IDENTIFIER.findall(query))
    if not names:
        return True
    if re.search(r"定义|实现|类|方法|入口|是否|这个|名为", query) or any(
        not word.isalpha() or not word[0].isupper() for word in names
    ):
        return False
    documented = {
        word
        for item in symbols
        for word in _IDENTIFIER.findall(item.card.partition(" ")[2].partition(" ")[2])
    }
    return names <= documented


def _rank_file(
    task: str, symbols: list[Symbol], *, single: Symbol | None, require_both: bool
) -> list[Symbol]:
    task = task.replace("\\", "/")
    paths = SOURCE_PATH.findall(task)
    if (
        len(paths) != 1
        or len(task) > 4096
        or not _SOURCE.fullmatch(paths[0])
        or _is_test(paths[0])
        or not 2 <= len(symbols) <= _FILE_LIMIT
        or redact_source(task) != task
    ):
        return []
    query = SOURCE_PATH.sub(" ", task).strip()
    if require_both:
        if not query or len({s.name for s in symbols}) != len(symbols):
            return []
    elif not _can_expand(task, query, symbols):
        return []
    if any(
        s.name.partition(":")[0] != paths[0]
        or len(s.name) > 150
        or PRIVATE_KEY.search(s.code)
        or redact_source(s.card) != s.card
        for s in symbols
    ):
        return []

    # 两路独立召回，不跨模型比较原始分值。仅普通辅助允许词项无命中。
    try:
        from .semantic_rank import open_ranker

        weights = symbol_scores(task, symbols)
        texts = [s.card.partition(":")[2].replace("_", " ") for s in symbols]
        with open_ranker() as ranker:
            scores = ranker.scores(query, texts)
        ranked = sorted(zip(scores, symbols, strict=True), key=lambda pair: -pair[0])
    except (ImportError, OSError, RuntimeError, ValueError, sqlite3.Error):
        if not require_both:
            log_event("retrieval.lexical", "文件语义检索不可用，沿用原定位", level=logging.WARNING)
        return []
    dense = [s for score, s in ranked if score > 0]
    if not dense:
        return []
    lexical = sorted(
        (s for s in symbols if weights[s.name] > 0), key=lambda s: (-weights[s.name], s.name)
    )
    if require_both and not lexical:
        return []
    # 沿用静态定位的四成门槛。唯一命中独占词项优势且进入语义前三时保留原结果。
    if (
        single is not None
        and lexical
        and lexical[0] == single
        and single in dense[:3]
        and (len(lexical) == 1 or weights[lexical[1].name] < LEXICAL_CUTOFF * weights[single.name])
    ):
        return []
    pool: list[Symbol] = []
    for pair in zip_longest(lexical, dense):
        for item in pair:
            if item and not any(_overlap(item, other) for other in pool):
                pool.append(item)
                if len(pool) == _LIMIT:
                    return pool
    return pool if len(pool) >= 2 else []


def _in_files(key: str, paths: set[str]) -> bool:
    name = key.partition(":")[0]
    return not paths or any(name == p or name.endswith("/" + p) for p in paths)


def _exact(index: SourceIndex, names: set[str], paths: set[str]) -> tuple[list[Symbol], bool]:
    """用户指定路径只收窄主定义。模型的词不参与消歧。"""
    counts: Counter[str] = Counter()
    matches = []
    has_duplicates = False
    for key in [s.name for s in index.definitions] + sorted(index.duplicates):
        qualified = key.partition(":")[2]
        if not _in_files(key, paths):
            continue
        leaf = qualified.rsplit(".", 1)[-1]
        if qualified not in names and leaf not in names:
            continue
        counts[qualified if qualified in names else leaf] += 1
        if key in index.duplicates:
            has_duplicates = True
        else:
            matches.append(index.symbols[key])
    return matches[:_LIMIT], has_duplicates or any(n > 1 for n in counts.values())


def search(index: SourceIndex, task: str, keywords: tuple[str, ...]) -> tuple[list[Symbol], bool]:
    """返回至多八个主定义候选及同名歧义。测试仅用于关联查找。"""
    text = task.replace("\\", "/")
    if _EXCLUDE.search(text):
        # 模型可能再次推荐已排除的目标，限制为原话中的正向线索。
        keywords = ()
        text = _EXCLUDE.sub("", text)
    paths = set(SOURCE_PATH.findall(text))
    text = SOURCE_PATH.sub(" ", text)
    keys, explicit = index.routes.from_task(text)
    if explicit:
        # 路径可以同时限定客户端文件。只沿该文件已有的请求边查找。
        targets = set(keys)
        if paths:
            keys = [
                s.name
                for s in index.definitions
                if _in_files(s.name, paths)
                and (s.name in targets or (s.name in index.contracts and s.refs & targets))
            ]
        if not keys:
            keys = [
                s.name
                for s in index.definitions
                if s.name in index.requests
                and _in_files(s.name, paths)
                and matches_request(text, index.requests[s.name])
            ]
        ambiguous = any(len(index.routes.resolve(*probe)) > 1 for probe in route_mentions(text))
        return [index.symbols[k] for k in keys[:_LIMIT]], ambiguous
    names = {word for word in _IDENTIFIER.findall(text) if len(word) > 1}
    if names:
        exact, ambiguous = _exact(index, names, paths)
        if exact or ambiguous:
            return exact, ambiguous
        # 明确点名且没有定义时，不能用正文里偶然出现的词替代它。
        if _NAMED.search(text):
            return [], False

    # 业务名可能在分词时被视为高频词。模型提出的标识符只做候选并保留原文匹配。
    selected, ambiguous = _exact(index, set(keywords), paths) if keywords else ([], False)
    query = text + " " + " ".join(keywords)
    terms = {word for word in _words(query) - _GENERIC if "的" not in word}
    # 用调用方预分词的快照计算 BM25。符号、签名与文档证据优先于正文中偶然提及。
    scores = _bm25(terms, index.terms) if 0 < len(terms) <= 256 else {}
    ranking: list[tuple[float, Symbol]] = []
    for i, score in scores.items():
        item = index.definitions[i]
        if not _in_files(item.name, paths):
            continue
        hits = terms & index.terms[i]
        if len(hits) < min(2, len(terms)):
            continue
        heading = _words(item.card.partition(":")[2])
        weight = 1 + len(hits & heading) / len(hits)
        ranking.append((score * weight, item))
    ranking.sort(key=lambda row: (-row[0], row[1].name))
    for score, item in ranking:
        if score < ranking[0][0] * 0.25 or len(selected) == _LIMIT:
            break
        if not any(_overlap(item, prev) for prev in selected):
            selected.append(item)
    if not selected and paths:
        # 文件存在但没有唯一符号线索时，只给候选，不推断用户指定了其中任意一项。
        candidates = [s for s in index.definitions if _in_files(s.name, paths)]
        return candidates[:_LIMIT], len(candidates) > 1
    return selected, ambiguous
