"""从核验过的答复差异选择固定核对方法。主题只在当前进程内比较。"""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from workbench.monitor.backend.json_body import parse_unique_json
from workbench.retrieval.section_retriever import _extract_query_terms

if TYPE_CHECKING:
    from workbench.capture.candidate_review import Review


@dataclass(frozen=True)
class Method:
    name: str
    focus: str


METHODS = {
    "R1": Method("漏选", "容易漏掉的直接定义、调用条件和边界分支"),
    "R2": Method("多选", "直接证据与仅名称相近、重复或无关的材料之间的区别"),
    "R3": Method("选错或分组偏差", "候选所属职责、调用方向及其与当前目标的对应关系"),
    "R4": Method("答复格式异常", "有效候选编号、允许的分组和输出格式限制"),
    "R5": Method("摘要纠正", "原始限制、已验证结果、未完成项和待确认事项的区别"),
}


def topic_terms(text: str) -> set[str]:
    terms, excluded = _extract_query_terms(text[:16000])
    return terms - excluded


def _picks(answer: str) -> set[tuple[str, int]]:
    data = parse_unique_json(answer)
    groups = data if isinstance(data, dict) else {"": data}
    picks: set[tuple[str, int]] = set()
    for role, values in groups.items():
        if not isinstance(values, list) or any(type(v) is not int for v in values):
            raise ValueError
        picks.update((role, v) for v in values)
    return picks


def classify(review: "Review") -> str | None:
    """仅比较同一份候选的编号和分组，不从评语猜测错因。"""
    item = review.item
    original = item.original
    if original is None or not review.proposal or item.candidate["stage"] == "a":
        return None
    if item.candidate["stage"] == "i":
        return "R5"
    if item.result["status"] == "failed":
        return (
            "R4" if item.result.get("reason") in ("json", "schema", "range", "duplicate") else None
        )
    before, after = _picks(original), _picks(review.proposal.answer)
    if before == after:
        return None
    if before < after:
        return "R1"
    if after < before:
        return "R2"
    return "R3"
