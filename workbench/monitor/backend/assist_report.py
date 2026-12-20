"""六组辅助评测的聚合归档。仅按归档所属卷校验，不读取当前题面或答案。"""

from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from workbench.evaluation.evidence_report import Split
from workbench.logger.event_labels import is_model_label

_MAX = 2**53 - 1
_Count = Annotated[int, Field(ge=0, le=_MAX)]
_Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_SIZES = {
    "diagnostic": {"A": 30, "B": 30, "C": 30, "D": 26, "E": 26, "F": 18},
    "holdout": {"B": 10, "D": 4, "E": 4, "F": 2},
}
_SELECTION = {"precision", "recall", "f1", "exact"}
_RANKED = _SELECTION | {"initial5", "final5"}
_LINKS = _RANKED | {"primary", "entered", "related", "lines"}
_ROLES = {"planning", "development", "testing", "review"}
_METRICS = {
    "A": _RANKED | {"empty"},
    "B": _RANKED | {"ambiguous", "lines"},
    "C": _SELECTION | {"filtered", "retained", "chars"},
    "D": _LINKS | {"caller", "test"},
    "E": _LINKS | _ROLES,
    "F": {"exact", "supplement", "empty"},
}


class _Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class _Metric(_Record):
    hits: _Count
    total: _Count

    @model_validator(mode="after")
    def check_counts(self) -> Self:
        if self.hits > self.total:
            raise ValueError("命中数超过分母")
        return self


class _Group(_Record):
    key: Literal["A", "B", "C", "D", "E", "F"]
    cases: _Count
    passed: _Count
    calls: _Count
    failures: _Count
    known_tokens: _Count
    usage_reports: _Count
    elapsed_ms: float = Field(ge=0, le=_MAX, allow_inf_nan=False)
    metrics: dict[str, _Metric]
    mrr: float | None = Field(default=None, ge=0, le=1, exclude_if=lambda v: v is None)

    def check_group(self, diagnostic: bool) -> None:
        m = self.metrics
        if (
            m.keys() != _METRICS[self.key]
            or self.passed > self.cases
            or self.calls > self.cases * 2
            or max(self.failures, self.usage_reports) > self.calls
            or (not self.usage_reports and self.known_tokens)
            or ("mrr" in self.model_fields_set) != (self.key in "ABDE")
            or ("mrr" in self.model_fields_set and self.mrr is None)
        ):
            raise ValueError("辅助题组指标或计量无效")
        if self.key != "F":
            self._check_selection(diagnostic)
        elif (
            m["exact"].total != self.cases
            or m["exact"].hits != self.passed
            or m["empty"].total != (4 if diagnostic else 0)
            or m["supplement"].total + m["empty"].total != self.cases
            or m["supplement"].hits + m["empty"].hits != self.passed
        ):
            raise ValueError("交接补选统计不符")

    def _check_selection(self, diagnostic: bool) -> None:
        m = self.metrics
        precision, recall, f1, exact = (m[k] for k in ("precision", "recall", "f1", "exact"))
        if (
            precision.hits != recall.hits
            or precision.total > 3 * self.cases
            or f1.hits != 2 * recall.hits
            or f1.total != precision.total + recall.total
            or exact.total != self.cases
            or exact.hits < self.passed
            or (self.key != "C" and (m["initial5"].total != recall.total or m["final5"] != recall))
        ):
            raise ValueError("选择统计与样本不符")
        if self.key == "A":
            if (
                m["empty"].total != 4
                or recall.total != self.cases - m["empty"].total
                or not 0 <= exact.hits - m["empty"].hits <= recall.hits
                or exact.hits != self.passed
            ):
                raise ValueError("语义检索正例或空选统计不符")
        elif self.key == "B":
            if (
                m["ambiguous"].total != (2 if diagnostic else 0)
                or recall.total != self.cases + (3 if diagnostic else 0)
                or exact.hits > recall.hits
                or m["lines"].total > min(exact.hits, self.cases - (12 if diagnostic else 0))
                or not 0 <= self.passed - m["lines"].hits <= (12 if diagnostic else 0)
            ):
                raise ValueError("定位与关键行统计不符")
        elif self.key in "DE":
            self._check_links(diagnostic)
        elif (
            not self.cases <= recall.total <= 3 * self.cases
            or m["filtered"].total != self.cases
            or m["retained"].total != recall.total
            or m["retained"].hits < recall.hits
            or not m["chars"].total
            or self.passed > m["filtered"].hits
        ):
            raise ValueError("长搜索文件或回执统计不符")

    def _check_links(self, diagnostic: bool) -> None:
        m = self.metrics
        # D 组原检索题直接检查调用方与测试，不进入角色选材和摘录。
        direct = 6 if diagnostic and self.key == "D" else 0
        located = m["primary"].hits - m["entered"].total
        complete = self.passed - m["lines"].hits
        if (
            m["recall"].total != self.cases
            or m["exact"] != m["primary"]
            or m["primary"].hits > m["recall"].hits
            or m["entered"].total > self.cases - direct
            or not 0 <= complete <= located <= direct
            or m["related"].total != m["entered"].hits
            or m["lines"].total != m["related"].hits
        ):
            raise ValueError("关联与摘录阶段分母不符")
        if self.key == "D":
            if any(m[k].total != direct or m[k].hits < complete for k in ("caller", "test")):
                raise ValueError("调用方或测试样本不符")
        elif (
            sum(m[k].hits for k in _ROLES) != self.passed
            or sum(m[k].total for k in _ROLES) != self.cases
        ):
            raise ValueError("角色合计不符")


class AssistReport(_Record):
    id: str = Field(pattern=r"^assist-[0-9a-f]{32}$")
    timestamp: str = Field(
        pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?\+00:00$"
    )
    model: str
    head: str = Field(pattern=r"^[0-9a-f]{40}$")
    bank_sha256: _Digest
    snapshot: _Digest
    split: Split
    groups: list[_Group] = Field(min_length=4, max_length=6)

    @model_validator(mode="after")
    def check_round(self) -> Self:
        datetime.fromisoformat(self.timestamp)
        sizes = _SIZES[self.split]
        if (
            not is_model_label("gemma.requested", self.model, "requested")
            or [(g.key, g.cases) for g in self.groups] != list(sizes.items())
            or sum(g.known_tokens for g in self.groups) > _MAX
            or sum(g.elapsed_ms for g in self.groups) > _MAX
        ):
            raise ValueError("辅助卷型号、组别、样本或总量无效")
        for group in self.groups:
            group.check_group(self.split == "diagnostic")
        return self
