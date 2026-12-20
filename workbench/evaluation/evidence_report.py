"""Gemma 专项评测的写入和读取契约。记录首个失分点、主定义名次和计量。"""

from datetime import datetime
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from workbench.logger.event_labels import is_model_label

type Split = Literal["diagnostic", "holdout"]
type Audience = Literal["planning", "development", "testing", "review"]
type Stage = Literal["rank", "primary", "role", "excerpt", "handoff"]
type Outcome = Literal[
    "passed",
    "pool_empty",
    "not_recalled",
    "wrong_primary",
    "related_absent",
    "wrong_related",
    "excerpt_missing",
    "wrong_handoff",
    "model_error",
]

# 每组按固定编号拆分。读档时不依赖当前工作区的题面和答案。
_GROUPS = {"A": (5, 3), "B": (8, 4), "C": (8, 4), "D": (8, 4), "E": (6, 2), "F": (5, 3)}
_MAX = 2**53 - 1


def case_ids(split: Split) -> list[str]:
    """固定诊断与盲测边界，避免抽样或题号重排导致混测。"""
    if split not in ("diagnostic", "holdout"):
        raise ValueError("未知的专项评测分组")
    ids: list[str] = []
    for group, (regular, reserved) in _GROUPS.items():
        start, count = (1, regular) if split == "diagnostic" else (regular + 1, reserved)
        ids.extend(f"{group}{n:02d}" for n in range(start, start + count))
    return ids


class _Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class EvidenceRanking(_Record):
    pool_size: int = Field(ge=0, le=8)
    initial_rank: int = Field(ge=0)
    selected: int = Field(ge=0, le=3)
    hit_rank: int = Field(ge=0)

    def matches_result(self, stage: Stage, outcome: Outcome) -> bool:
        if (
            self.pool_size == 1
            or self.initial_rank > self.pool_size
            or self.selected > self.pool_size
            or self.hit_rank > self.selected
        ):
            return False
        if stage == "rank":
            is_empty = self.pool_size == 0
            return self.initial_rank == self.selected == 0 and is_empty == (outcome == "pool_empty")
        if not self.initial_rank or stage == "handoff":
            return False
        is_exact = self.selected == self.hit_rank == 1
        if stage == "primary":
            if outcome == "model_error":
                return self.selected == 0
            # 选项不重复，选完整个候选池必然包含目标。
            return not is_exact and (self.selected < self.pool_size or self.hit_rank > 0)
        return is_exact


class EvidenceRow(_Record):
    id: str = Field(pattern=r"^[A-F][0-9]{2}$")
    role: Audience
    stage: Stage
    outcome: Outcome
    calls: int = Field(ge=0, le=2)
    known_tokens: int = Field(ge=0, le=_MAX)
    usage_reports: int = Field(ge=0, le=2)
    elapsed_ms: float = Field(ge=0, le=_MAX, allow_inf_nan=False)
    ranking: EvidenceRanking | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def validate_result(self) -> Self:
        if self.usage_reports > self.calls or (not self.usage_reports and self.known_tokens):
            raise ValueError("专项用量与实际调用不符")
        if (self.id[0] == "E") != (self.stage == "handoff"):
            raise ValueError("交接题与其它阶段不能混用")
        requires_link = self.id[0] in ("B", "C")
        match self.stage:
            case "rank":
                valid = self.calls == 0 and self.outcome in ("pool_empty", "not_recalled")
            case "primary":
                valid = self.calls == 1 and self.outcome in ("wrong_primary", "model_error")
            case "role":
                valid = (
                    (self.calls == 2 and self.outcome == "model_error")
                    or (requires_link and self.calls == 1 and self.outcome == "related_absent")
                    or (requires_link and self.calls == 2 and self.outcome == "wrong_related")
                )
            case "excerpt":
                # 没有补充候选时无需再次调用，关联题此时已在 role 阶段结束。
                valid = self.calls >= (2 if requires_link else 1) and self.outcome in (
                    "passed",
                    "excerpt_missing",
                )
            case "handoff":
                valid = self.calls == 1 and self.outcome in (
                    "passed",
                    "wrong_handoff",
                    "model_error",
                )
        if not valid:
            raise ValueError("题组、调用次数与首个失分阶段不符")
        if "ranking" in self.model_fields_set and (
            self.ranking is None or not self.ranking.matches_result(self.stage, self.outcome)
        ):
            raise ValueError("专项主定义名次与判分结果不符")
        return self


class EvidenceReport(_Record):
    id: str = Field(pattern=r"^evidence-[0-9a-f]{32}$")
    timestamp: str = Field(
        pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)$"
    )
    model: str
    head: str = Field(pattern=r"^[0-9a-f]{40}$")
    dirty: bool
    bank_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    snapshot: str = Field(pattern=r"^[0-9a-f]{64}$")
    split: Split
    rows: list[EvidenceRow] = Field(min_length=20, max_length=40)

    @model_validator(mode="after")
    def validate_round(self) -> Self:
        datetime.fromisoformat(self.timestamp)
        if not is_model_label("gemma.requested", self.model, "requested"):
            raise ValueError("专项评测型号无法核实")
        if [row.id for row in self.rows] != case_ids(self.split):
            raise ValueError("专项题号不完整或顺序不符")
        if len({row.ranking is not None for row in self.rows if row.stage != "handoff"}) > 1:
            raise ValueError("专项主定义名次记录不完整")
        if (
            sum(r.known_tokens for r in self.rows) > _MAX
            or sum(r.elapsed_ms for r in self.rows) > _MAX
        ):
            raise ValueError("专项计量超出可展示范围")
        return self
