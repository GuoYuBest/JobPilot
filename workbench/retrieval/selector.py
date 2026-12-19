"""主定义筛选和同名候选的优先核实建议。"""

import keyword
import re

from workbench.models.gemma import GemmaSession
from workbench.retrieval.code_index import Symbol
from workbench.retrieval.code_search import (
    _EXCLUDE,
    _GENERIC,
    _IDENTIFIER,
    _SOURCE,
    build_candidate_cards,
)
from workbench.retrieval.project_ranking import _NOISE, _words
from workbench.retrieval.query import COMPLETE_LIST, can_discover, named_targets
from workbench.retrieval.routes import route_mentions
from workbench.tools.tool_scope import redact_source


def select_definitions(session: GemmaSession, task: str, pool: list[Symbol]) -> list[Symbol]:
    # 直接调用和测试另由索引扩展，模型只判断主定义。
    focus = "只选直接实现任务目标的最小定义集合，单一目标只选一个。调用方和测试另查。\n"
    return [pool[i - 1] for i in session.select(focus + task, build_candidate_cards(pool))]


_CARD_WORD = re.compile(r"[A-Za-z][A-Za-z0-9]+|[\u3400-\u9fff]{2,}")
_CARD_NOISE = (
    _GENERIC
    | {w.casefold() for w in keyword.kwlist}
    | set(
        "self cls str int bool dict list tuple set float any type function const let var export "
        "interface null undefined this new default public private static void find locate "
        "the of to is in on by for with where from and or which "
        "查找 定义 方法 入口 哪个 哪些 如何 进行 以及 对应 用于 这个".split()
    )
)
# 先断开相邻的通用词，避免把“定位函数”中间的“位函”当成线索。
_CARD_BREAK = re.compile(
    r"[的和与及]|" + "|".join(sorted(w for w in _NOISE | _CARD_NOISE if not w.isascii()))
)


def _matching_phrases(task: str, text: str, terms: set[str]) -> tuple[str, ...]:
    """只截取任务原词。中文相邻二元词还须在同一处连续出现。"""
    if not terms:
        return ()
    phrases: list[str] = []
    for word in _CARD_WORD.findall(task):
        if word.isascii():
            if len(word) <= 16 and word.casefold() in terms:
                phrases.append(word)
            continue
        start = 0
        while start + 1 < len(word):
            if word[start : start + 2] not in terms:
                start += 1
                continue
            end = start + 2
            while (
                end < min(start + 8, len(word))
                and word[end - 1 : end + 1] in terms
                and word[start : end + 1] in text
            ):
                end += 1
            phrases.append(word[start:end])
            start = end
    # 等长时沿用原话顺序，短词不重复占用已经包含它的长片段的预算。
    chosen: list[str] = []
    for phrase in sorted(phrases, key=len, reverse=True):
        if not any(phrase.casefold() in item.casefold() for item in chosen):
            chosen.append(phrase)
            if len(chosen) == 2:
                break
    return tuple(chosen)


def candidate_evidence(symbol: Symbol, task: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """分别提取与文档摘要、定义正文重合的任务词，不能据此推断语义等价。"""
    doc = symbol.card.removeprefix(symbol.name).strip().partition(" ")[2]
    if len(task) > 4096 or any(redact_source(value) != value for value in (task, doc, symbol.code)):
        return (), ()
    query = _CARD_BREAK.sub(" ", _SOURCE.sub(" ", _EXCLUDE.sub(" ", task)))
    terms = _words(query) - _CARD_NOISE - _words(symbol.name.partition(":")[2])
    if not terms or len(terms) > 256:
        return (), ()
    heading = terms & _words(doc)
    body = (terms - heading) & _words(symbol.code)
    return _matching_phrases(query, doc, heading), _matching_phrases(query, symbol.code, body)


_PLURAL = re.compile(
    r"各个|各自|分别|都|均|列出|列举|哪些|对比|比较|一并|同时|各处|"
    r"歧义|无法确定|未确定|待确认|禁止|忽略|跳过|"
    r"\b(?:all|each|both|every|list|compare|ambiguous|either)\b",
    re.I | re.ASCII,
)


_MULTIPLE = re.compile(r"(?:[两俩二三四五六七八九十几多]|[2-9]|\d{2,})\s*(?:处|个|种|项|份|条|者)")
_SINGLE = re.compile(r"哪一?(?:处|个|种|项|份|条)|其中一(?:处|个)|择一|二选一")


def prefer_definition(
    session: GemmaSession, task: str, pool: list[Symbol], duplicates: set[str]
) -> Symbol | None:
    """只建议先核实哪一处。模型无法消除静态歧义，不能隐藏其它定义。"""
    if (
        not 2 <= len(pool) <= 3
        or not can_discover(task)
        or COMPLETE_LIST.search(task)
        or _PLURAL.search(task)
        or (_MULTIPLE.search(task) and not _SINGLE.search(task))
        or named_targets(re.sub(r"(?:的)?(?:函数|方法|类|定义|接口|实现)", " ", task))
        or route_mentions(task)
    ):
        return None

    def leaf(key: str) -> str:
        return key.partition(":")[2].rsplit(".", 1)[-1]

    target = leaf(pool[0].name)
    names = _IDENTIFIER.findall(task)
    if (
        target not in names
        or any("." in name for name in names)
        or any(leaf(s.name) != target for s in pool)
        or any("$" in s.name.partition(":")[2] for s in pool)
        # 重复类会连同其成员一起被索引排除，不能据剩余叶名推断候选齐全。
        or duplicates
    ):
        return None

    cards = build_candidate_cards(pool)
    # 与每个完整定义核对，防止较长词的子串或被候选卡截去的词被当成独有线索。
    texts = [s.code.casefold() for s in pool]
    supported: set[int] = set()
    for i, symbol in enumerate(pool):
        doc, body = candidate_evidence(symbol, task)
        if any(
            all(j == i or word.casefold() not in text for j, text in enumerate(texts))
            for word in (*doc, *body)
        ):
            supported.add(i + 1)
        calls = [j for j, other in enumerate(pool, 1) if other.name in symbol.calls]
        if calls:
            cards[i] += f" 直接调用{calls}"
        if doc:
            cards[i] += " 职责词 " + "、".join(doc)
        if body:
            cards[i] += " 正文词 " + "、".join(body)
    if not supported:
        return None
    focus = (
        "同名定义中只推荐一个最符合任务职责的实现。职责词、正文词仅表示原词重合，"
        "结合限定名、签名和直接调用判断。证据不足或多个都符合时返回 []。\n"
    )
    try:
        ids = session.select(focus + task, cards)
    except (ValueError, RuntimeError):
        return None
    return pool[ids[0] - 1] if len(ids) == 1 and ids[0] in supported else None
