"""在本机按决策汇总 Gemma 经验检索。只向监测台交付计数和比率。"""

import sqlite3
from collections import Counter
from typing import get_args

from workbench.agents import Role
from workbench.capture.candidate_review import Review
from workbench.capture.candidates import _reviews
from workbench.capture.decisions import Stage
from workbench.capture.sample_store import observation_sources
from workbench.evaluation.evaluation import Measurements
from workbench.knowledge import corrections, gemma

_STAGES = (*get_args(Stage.__value__), "desktop_b")


class CorrectionGroup(Measurements):
    calls: int
    reviewed: int
    corrected: int
    correction_rate: float | None


class StageEffects(Measurements):
    stage: str
    legacy: int
    skipped: int
    errors: int
    queries: int
    matched: int
    provided: int
    failed: int
    adopted: int
    feedback: int
    hit_rate: float | None
    adoption_rate: float | None
    with_hint: CorrectionGroup
    without_hint: CorrectionGroup


class GemmaEffects(Measurements):
    unavailable: bool
    invalid: int
    rows: list[StageEffects]


def _adoption(stage: str, actions: set[str]) -> bool | None:
    if stage == "desktop_b":
        return None
    if actions & {"rejected", "unused"}:
        return False
    # C/G 必须有签收；H 只能核实精简副本生成；I 的 prepared 不能证明最终采用。
    expected = {"c": "delivered", "g": "delivered", "h": "prepared"}.get(stage, "applied")
    return True if expected in actions else None


def _observe(review: Review, counts: dict[str, Counter[str]]) -> None:
    item = review.item
    stage = "desktop_b" if item.metadata["source"] == "desktop" else item.candidate["stage"]
    result = item.result
    row = counts.setdefault(stage, Counter())
    if "lookup" not in result:
        row["legacy"] += 1
        return
    lookup = result["lookup"]
    if lookup not in ("skipped", "error", "miss", "matched", "provided"):
        raise ValueError("检索状态无效")
    provided = lookup == "provided"
    system = result["messages"][0]["content"]
    if provided != system.startswith("【Gemma 经验 v1/") or (
        provided and not gemma.has_reference(item.candidate["stage"], system)
    ):
        raise ValueError("提示与实际输入不一致")
    if lookup in ("skipped", "error"):
        row[lookup] += 1
        return
    if item.candidate.get("role") in (Role.TEST_ENGINEER.value, Role.CODE_REVIEWER.value):
        raise ValueError("独立验证不能带入经验")
    row["queries"] += 1
    row["matched"] += int(lookup != "miss")
    success = result["status"] == "success"
    row["failed"] += int(not success)
    if lookup == "matched":
        return
    if provided and success:
        adopted = _adoption(stage, {u["action"] for u in item.uses})
        if adopted is not None:
            row["feedback"] += 1
            row["adopted"] += int(adopted)
    group = "with" if provided else "without"
    row[group] += 1
    if review.state == "approved":
        row[group + "_reviewed"] += 1
        row[group + "_corrected"] += int(corrections.classify(review) is not None)


def _group(row: Counter[str], name: str) -> CorrectionGroup:
    calls = row[name]
    reviewed = row[name + "_reviewed"]
    corrected = row[name + "_corrected"]
    return CorrectionGroup(
        calls=calls,
        reviewed=reviewed,
        corrected=corrected,
        correction_rate=corrected / calls if reviewed else None,
    )


def _stage(stage: str, row: Counter[str]) -> StageEffects:
    return StageEffects(
        stage=stage,
        legacy=row["legacy"],
        skipped=row["skipped"],
        errors=row["error"],
        queries=row["queries"],
        matched=row["matched"],
        provided=row["with"],
        failed=row["failed"],
        adopted=row["adopted"],
        feedback=row["feedback"],
        hit_rate=row["matched"] / row["queries"] if row["queries"] else None,
        adoption_rate=row["adopted"] / row["feedback"] if row["feedback"] else None,
        with_hint=_group(row, "with"),
        without_hint=_group(row, "without"),
    )


def read_gemma_effects(periods: list[int], now: float) -> dict[int, GemmaEffects]:
    totals = {days: {stage: Counter[str]() for stage in _STAGES} for days in periods}
    invalid: Counter[int] = Counter()
    try:
        for snapshot in observation_sources(max(periods)):
            windows = periods
            try:
                if snapshot is None or not 0 < snapshot.started_at <= now:
                    raise ValueError("请求时间无效")
                windows = [d for d in periods if snapshot.started_at >= now - d * 86400]
                if not windows:
                    continue
                # 一次请求可跨多批恢复；先核实全部调用和当前审核版本，再合并。
                counts: dict[str, Counter[str]] = {}
                for review in _reviews(snapshot):
                    _observe(review, counts)
            except (ValueError, TypeError, LookupError, RecursionError):
                invalid.update(windows)
                continue
            for days in windows:
                for stage, row in counts.items():
                    totals[days][stage].update(row)
    except (OSError, RuntimeError, sqlite3.Error):
        return {d: GemmaEffects(unavailable=True, invalid=0, rows=[]) for d in periods}
    return {
        days: GemmaEffects(
            unavailable=False,
            invalid=invalid[days],
            rows=[_stage(stage, row) for stage, row in stages.items()],
        )
        for days, stages in totals.items()
    }
