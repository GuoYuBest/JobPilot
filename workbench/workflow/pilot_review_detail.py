"""只从约定词和本轮验收编号生成审查说明。说明不参与续审授权。"""

from collections.abc import Collection
from typing import NamedTuple, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from workbench.agents.pilot_scenarios import Criterion


class _Explanation(NamedTuple):
    reason: str
    missing: str
    owner: str = "桌面宿主"


_BUSINESS = {
    "missing_test": _Explanation("测试覆盖不足", "能识别错误的测试断言", "测试 Agent"),
    "missing_runtime": _Explanation("运行证据不足", "目标版本的实测结果"),
    "missing_evidence": _Explanation("验收证据不足", "对应验收项的核对依据"),
}
_TECHNICAL = {
    "output_truncated": _Explanation("输出截断", "完整的审查输出"),
    "tool_unavailable": _Explanation("工具不可用", "工具核验结果"),
    "evidence_unavailable": _Explanation("证据不可读", "可读取的同候选证据"),
}
_EXPLANATIONS = {
    **_BUSINESS,
    **_TECHNICAL,
    "incomplete_coverage": _Explanation("逐项核实依据不全", "完整的逐项审查结论"),
    "unconfirmed": _Explanation("原因未确认", "可核实的原因"),
    "filtered": _Explanation("说明已过滤", "可安全展示的说明"),
}


class MixedReviewItem(BaseModel):
    """同一验收项允许同时有已定位失败和未核实部分。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)
    criterion: Criterion
    path: str | None = Field(default=None, exclude_if=lambda value: value is None)
    summary: str | None = Field(default=None, exclude_if=lambda value: value is None)
    reason: str = "failed"

    @model_validator(mode="after")
    def _check(self) -> Self:
        if (
            self.reason not in ("failed", "passed", *_BUSINESS, *_TECHNICAL)
            or ("path" in self.model_fields_set) != bool(self.path)
            or ("summary" in self.model_fields_set) != bool(self.summary)
            or bool(self.path) != bool(self.summary)
            or self.reason == "failed"
            and not self.path
            or self.reason == "passed"
            and self.path
        ):
            raise ValueError("混合审查须明确各项结论并完整定位失败")
        return self

    def describe(self) -> str:
        labels = ["失败"] if self.path else []
        if self.reason == "passed":
            labels.append("通过")
        elif self.reason != "failed":
            labels.append(_EXPLANATIONS[self.reason].reason)
        return f"{self.criterion} {'、'.join(labels)}"


class ReviewBlockDetail(BaseModel):
    """混合结果的定位仅供原宿主回查。监测说明只使用固定分类与编号。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)
    category: str
    criteria: tuple[Criterion, ...] = Field(default=(), max_length=8)
    mixed: tuple[MixedReviewItem, ...] = Field(
        default=(), max_length=8, exclude_if=lambda value: not value
    )

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.category == "mixed":
            if (
                self.criteria
                or len({item.criterion for item in self.mixed}) != len(self.mixed)
                or not any(item.path for item in self.mixed)
                or not any(item.reason in (*_BUSINESS, *_TECHNICAL) for item in self.mixed)
            ):
                raise ValueError("混合审查必须同时保留失败和缺项或技术阻塞")
            return self
        if (
            self.mixed
            or self.category not in _EXPLANATIONS
            or bool(self.criteria) != (self.category in _BUSINESS)
            or len(set(self.criteria)) != len(self.criteria)
        ):
            raise ValueError("审查说明分类或关联无效")
        return self

    def describe(self) -> str:
        if self.mixed:
            return "验收项 " + "，".join(item.describe() for item in self.mixed) + "。"
        info = _EXPLANATIONS[self.category]
        criteria = ",".join(self.criteria) or "未指定"
        return f"{info.reason}。验收项 {criteria}。缺少{info.missing}。建议由{info.owner}核实。"


def describe_block(
    summary: str, technical_reason: str | None, criteria: Collection[str], *, incomplete: bool
) -> ReviewBlockDetail:
    if incomplete:
        return ReviewBlockDetail(category="incomplete_coverage")
    if technical_reason:
        return ReviewBlockDetail(category=technical_reason)
    if summary == "unconfirmed":
        return ReviewBlockDetail(category="unconfirmed")
    category, _, items = summary.partition(" | ")
    labels = tuple(items.split(","))
    if (
        category in _BUSINESS
        and len(labels) == len(set(labels))
        and all(label in criteria for label in labels)
    ):
        return ReviewBlockDetail(category=category, criteria=labels)
    return ReviewBlockDetail(category="filtered")
