"""在本机把全库事件归为固定技术类别。浏览器和生成模型都不能选择来源。"""

import hashlib
import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from workbench.capture.case_events import Row
from workbench.knowledge.dataset_generator import TOPICS

from .case_history import read_history

_ORIGINS = ("desktop", "workbench", "evaluation", "monitor")
_EVENTS = {
    "codex.timeout": "timeout",
    "desktop.timeout": "timeout",
    "desktop.test.failed": "validation",
    "desktop.review.failed": "review",
    "desktop.tool.failed": "tool_result",
    "issue.review": "review",
    "issue.test": "validation",
    "agent.review.failed": "review",
    "agent.defects": "validation",
    "evaluation.unresolved": "validation",
    "evaluation.repair": "validation",
    "execution.invalid": "contract",
    "agent.review.invalid": "contract",
    "intent.blocked": "permission",
    "tool.unconfirmed": "tool_result",
    "model.failed": "model",
}
_FAILURES = {
    "代码检查未通过": "python_check",
    "测试未通过": "validation",
    "权限不足": "permission",
    "语法错误": "tool_syntax",
    "工具参数无效": "tool_syntax",
    "检索无匹配": "search_miss",
}


def _topic(event: Row) -> str | None:
    code, stage = event["event"], event.get("stage")
    if code == "tool.failed":
        parts = event["message"].split(" · ")
        tool, reason = event.get("failure", (parts[-2] if len(parts) > 2 else None, parts[-1]))
        if tool == "read_batch" and reason in {"读取范围无效", "工具参数无效"}:
            return "batch_read"
        return _FAILURES.get(reason, "tool_result")
    if code == "desktop.reported":
        return {"test": "validation", "review": "review"}.get(stage or "")
    if code in {"gemma.failure", "gemma.correction"}:
        return "material" if stage in ("g", "h", "i") else "retrieval"
    if code.startswith("material."):
        return "material"
    if code.startswith("retrieval."):
        return "retrieval"
    return _EVENTS.get(code)


@dataclass(frozen=True)
class Inventory:
    digest: str
    sources: dict[str, int]
    topics: dict[str, int]
    excluded: int
    incomplete: bool
    invalid: int


def inventory(directory: Path, reports: Path) -> Inventory:
    data = read_history(directory, reports=reports, include_events=True)
    sources = {key: 0 for key in _ORIGINS}
    topics = Counter[str]()
    fingerprints = []
    excluded = 0
    incomplete = bool(data.get("incomplete") or data["invalid"])
    for row in data["items"]:
        sources[row["origin"]] += 1
        events = row["events"]
        gap = any(e["event"] == "capture.gap" for e in events)
        incomplete |= gap
        # 缺口不代表已观察到的事件无效。只计明确的技术信号，不推断缺失内容。
        keys: set[str] = set()
        if row["status"] != "dismissed":
            keys.update(TOPICS.keys() & row.get("categories", ()))
            keys.update(key for e in events if (key := _topic(e)) in TOPICS)
        if keys:
            topics.update(keys)
        else:
            excluded += 1
        # 日常案例的原 version 不包含补充日志。对原始事件做本地摘要，不持久化原文。
        raw = json.dumps([row, sorted(keys)], sort_keys=True, ensure_ascii=False).encode()
        fingerprints.append(hashlib.sha256(raw).hexdigest())
    basis = json.dumps(["dataset-v1", sorted(fingerprints), incomplete, data["invalid"]])
    return Inventory(
        hashlib.sha256(basis.encode()).hexdigest(),
        sources,
        dict(topics),
        excluded,
        incomplete,
        data["invalid"],
    )
