"""只从约定词和本轮验收编号生成审查说明。说明不参与续审授权。"""

from collections.abc import Collection
from typing import Annotated, NamedTuple, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator


class _Explanation(NamedTuple):
    reason: str
    missing: str
    owner: str = "桌面宿主"


_BUSINESS = {
    "missing_test": _Explanation("测试覆盖不足", "能识别错误的测试断言", "测试 Agent"),
    "missing_runtime": _Explanation("运行证据不足", "目标版本的实测结果"),
    "missing_evidence": _Explanation("验收证据不足", "对应验收项的核对依据"),
}
_EXPLANATIONS = {
    **_BUSINESS,
    "output_truncated": _Explanation("输出截断", "完整的审查输出"),
    "tool_unavailable": _Explanation("工具不可用", "工具核验结果"),
    "evidence_unavailable": _Explanation("证据不可读", "可读取的同候选证据"),
    "incomplete_coverage": _Explanation("逐项核实依据不全", "完整的逐项审查结论"),
    "unconfirmed": _Explanation("原因未确认", "可核实的原因"),
    "filtered": _Explanation("说明已过滤", "可安全展示的说明"),
}


class ReviewBlockDetail(BaseModel):
    """持久化固定分类与编号。只用本地词表展开说明，禁止回显自由文本。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)
    category: str
    criteria: tuple[Annotated[str, StringConstraints(pattern=r"^A[1-8]$")], ...] = Field(
        default=(), max_length=8
    )

    @model_validator(mode="after")
    def _check(self) -> Self:
        if (
            self.category not in _EXPLANATIONS
            or bool(self.criteria) != (self.category in _BUSINESS)
            or len(set(self.criteria)) != len(self.criteria)
        ):
            raise ValueError("审查说明分类或关联无效")
        return self

    def describe(self) -> str:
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
