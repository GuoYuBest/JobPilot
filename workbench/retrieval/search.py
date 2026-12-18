"""优先核对任务点名的符号，其余按当前快照中的检索词和定义打分。"""

import re
from collections import Counter

from workbench.retrieval.code_index import Symbol
from workbench.retrieval.code_search import _EXCLUDE, _GENERIC, _IDENTIFIER, _overlap
from workbench.retrieval.project_ranking import _bm25, _words

from .index import SourceIndex
from .query import SOURCE_PATH
from .routes import matches_request, route_mentions

_NAMED = re.compile(
    r"(?:\b[A-Za-z_]\w*\.\w+|\b[A-Za-z]\w*_\w+)\s*(?:的?定义|的?实现|函数|方法|类|\()",
    re.ASCII,
)
_LIMIT = 8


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
