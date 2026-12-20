"""只对已经按角色投影的技术说明选句，原交接和验证依据不变。"""

import json
import re
from copy import deepcopy

from workbench.capture import decisions
from workbench.logger import is_request_tracked
from workbench.models.material_selection import record_delivery, select_material

_PROTECTED = re.compile(
    r"[|@/\\\d：:！？?!]|不|未|禁|需|应|须|只|仅|限|条件|前提|失败|异常|错误|风险|"
    r"待|缺|拒|无|保留|依赖|约束|冲突|授权|跳过|除非|如果|否则|"
    r"\b(?:no|not|never|must|only|required?|fail\w*|error|unless|if|skip\w*|unknown)\b",
    re.I,
)


def _guard_handoff(request_id: str) -> None:
    from workbench.workflow.intent.task_state import MonitoringInterruptedError
    from workbench.workflow.task_store import check_cancellation

    if not is_request_tracked(request_id):
        raise MonitoringInterruptedError("交接监测中断")
    check_cancellation(request_id, in_flight=True)


def compact_handoff(material: dict[str, object], request_id: str) -> str:
    """一次选择覆盖可见说明。用省略号标明缺口，不改写引用指向的原文。"""
    before = json.dumps(material, ensure_ascii=False, separators=(",", ":"))
    projected = deepcopy(material)
    document = projected.get("document")
    if not isinstance(document, dict):
        decisions.skip("h", "ineligible")
        return before
    fields = [(document, "feasibility")]
    dependencies = projected.get("dependencies")
    if isinstance(dependencies, list):
        refs = {item.get("change_ref") for item in dependencies}
        fields.extend(
            (item, "change") for item in dependencies if f"T{item['id']}.change" not in refs
        )
    history = projected.get("repair_history")
    if isinstance(history, list):
        fields.extend((item["fix"], "change") for item in history)

    candidates: list[str] = []
    positions: list[tuple[list[str], int]] = []
    sections = []
    for record, key in fields:
        value = record.get(key)
        if not isinstance(value, str) or "|" in value:
            continue
        sentences = re.split(r"(?<=[。！？\n])", value)
        sections.append((record, key, sentences))
        for i, sentence in enumerate(sentences):
            if (
                len(candidates) < 24
                and 2 <= len(sentence.strip()) <= 150
                and not _PROTECTED.search(sentence)
            ):
                candidates.append(f"{key} {sentence}")
                positions.append((sentences, i))
    if not candidates:
        decisions.skip("h", decisions.NO_OPTIONS)
        return before
    previous = decisions.latest("h")
    selected = select_material("handoff", candidates, lambda: _guard_handoff(request_id))
    decision_key = decisions.latest("h")
    for number, (sentences, index) in enumerate(positions, 1):
        if number not in selected:
            sentences[index] = "…"
    for record, key, sentences in sections:
        value = "".join(sentences)
        if value.strip("… \t\r\n"):
            record[key] = value
    after = json.dumps(projected, ensure_ascii=False, separators=(",", ":"))
    record_delivery(
        "handoff", before, after, decision_key=decision_key if decision_key != previous else None
    )
    return after
