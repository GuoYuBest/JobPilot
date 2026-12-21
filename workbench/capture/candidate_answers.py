"""用采集调用的真实输出契约核对纠正答复。语义及修正证据仍须人工复核。"""

import json
import re

from workbench.context.context_compression import _GEMMA_PROMPT, _count_body
from workbench.knowledge.gemma import matches_summary
from workbench.models import material_selection, query_features
from workbench.monitor.backend.json_body import parse_unique_json

from .candidate_records import Candidate


def _check_terms(item: Candidate, answer: str) -> None:
    if item.result["schema"] != query_features._CODE_TERMS.json_schema():
        raise ValueError
    terms = query_features._CODE_TERMS.validate_json(answer, strict=True)
    if len(set(map(str.casefold, terms))) != len(terms) or any(
        not query_features._WORD.fullmatch(term)
        or query_features._FORBIDDEN.search(term)
        or term == item.candidate["subject"].strip()
        for term in terms
    ):
        raise ValueError


def _check_roles(item: Candidate, answer: str, size: int) -> None:
    provided = item.candidate["provided"]
    if (
        not isinstance(provided, list)
        or not 1 <= len(provided) < size <= 16
        or any(type(i) is not int for i in provided)
    ):
        raise ValueError
    query_features._validate_picks(tuple(provided), range(1, size + 1))
    allowed = [i for i in range(1, size + 1) if i not in provided]
    if query_features._role_schema(allowed) != item.result["schema"]:
        raise ValueError
    groups = query_features._RoleExtras.model_validate(parse_unique_json(answer))
    for picks in groups.map_roles().values():
        query_features._validate_picks(picks, allowed)


def _check_selection(item: Candidate, answer: str) -> None:
    stage = item.candidate["stage"]
    size = len(item.candidate["candidates"])
    if stage in ("e", "de") or (stage == "d" and "provided" in item.candidate):
        _check_roles(item, answer, size)
        return
    if "provided" in item.candidate:
        raise ValueError
    if stage in ("b", "c", "d", "f") and 1 <= size <= 8:
        schema = query_features._selection_schema(size)
        picks = query_features._PICKS.validate_json(answer, strict=True)
    elif stage in ("g", "h") and 1 <= size <= 24:
        kinds = ("handoff",) if stage == "h" else ("read", "diff", "test")
        if item.candidate["kind"] not in kinds:
            raise ValueError
        schema = material_selection._IDS.json_schema()
        picks = tuple(material_selection._IDS.validate_json(answer, strict=True))
    else:
        raise ValueError
    if schema != item.result["schema"]:
        raise ValueError
    query_features._validate_picks(picks, range(1, size + 1))


def _check_summary(item: Candidate, answer: str) -> None:
    # 只从宿主系统消息提取分段上限，历史正文即使出现相同字样也不修改预算。
    system = item.result["messages"][0]
    if item.result["schema"] is not None or system["role"] != "system":
        raise ValueError
    text = system["content"]
    match = re.search(r"不超过 ([1-9][0-9]*) 个估算 Token。\Z", text)
    if not match:
        raise ValueError
    limit = int(match[1])
    expected = _GEMMA_PROMPT.format_messages(history=[], limit=limit)[0].text
    if not matches_summary(text, expected) or _count_body(answer.strip()) > limit:
        raise ValueError


def _check_change(original: str, answer: str) -> None:
    # 无效 JSON 也能纠正。按 JSON 文本比较以区分 true、1 与 1.0。
    try:
        prior = parse_unique_json(original)
    except (ValueError, RecursionError):
        return
    if json.dumps(prior, sort_keys=True) == json.dumps(parse_unique_json(answer), sort_keys=True):
        raise ValueError


def validate_answer(item: Candidate, answer: str) -> None:
    """只接受有实际答复的可回查修正。失败不将模型消息或输入正文带进错误。"""
    if item.result.get("reason") == "model":
        raise ValueError("无法核实答复所属模型，仅可查看或拒绝")
    try:
        original = item.original
        if original is None or not answer.strip():
            raise ValueError
        stage = item.candidate["stage"]
        if (
            item.metadata.get("source") == "desktop"
            and stage == "b"
            and item.result["status"] == "success"
            and original == answer
        ):
            _check_selection(item, answer)
            return
        if original.strip() == answer.strip():
            raise ValueError
        if stage == "i":
            _check_summary(item, answer)
            return
        if stage == "a":
            _check_terms(item, answer)
        else:
            _check_selection(item, answer)
        _check_change(original, answer)
    except (ValueError, TypeError, AttributeError, KeyError, IndexError, RecursionError):
        raise ValueError("缺少原答复、纠正内容无变化或不符合采集时的输出约束") from None
