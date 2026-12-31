"""宿主显式核对一项预先确定的业务断言。只比较隔离执行的观察，不执行或签收检查。"""

from dataclasses import dataclass
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator

_Line = Annotated[str, StringConstraints(min_length=1, max_length=160, pattern=r"\S")]
type Value = _Line | int | bool
type Verdict = Literal["detected", "missed", "false_rejection", "unverified"]


class _Record(BaseModel):
    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        frozen=True,
        revalidate_instances="always",
        hide_input_in_errors=True,
    )


def _equal(left: Value, right: Value) -> bool:
    # 动作计数 1 不能由成功标记 True 代替。
    return type(left) is type(right) and left == right


class Reading(_Record):
    point: _Line
    value: Value


class Unavailable(_Record):
    point: _Line
    reason: _Line


@dataclass(frozen=True, slots=True)
class Comparison:
    assertion: "BusinessAssertion"
    control: Reading | Unavailable
    variant: Reading | Unavailable
    verdict: Verdict
    reason: str


class BusinessAssertion(_Record):
    """先固定位置、合法预期及要识别的特定错误。两次执行必须来自同一项受控对照。"""

    point: _Line
    expected: Value
    fault: Value

    @model_validator(mode="after")
    def check_values(self) -> Self:
        if type(self.expected) is not type(self.fault) or _equal(self.expected, self.fault):
            raise ValueError("正确值和目标错误值须类型相同且可以区分")
        return self

    def _read(self, sample: Reading | Unavailable | None) -> Reading | Unavailable:
        if sample is None:
            return Unavailable(point=self.point, reason="缺少回执")
        if isinstance(sample, Unavailable):
            return Unavailable.model_validate(sample)
        return Reading.model_validate(sample)

    def compare(
        self, control: Reading | Unavailable | None, variant: Reading | Unavailable | None
    ) -> Comparison:
        """仅双方都有同一位置的可比结果时，按同一断言区分误拒、漏检和检出。"""
        good = self._read(control)
        bad = self._read(variant)

        def result(verdict: Verdict, reason: str) -> Comparison:
            return Comparison(self, good, bad, verdict, reason)

        if isinstance(good, Unavailable) or isinstance(bad, Unavailable):
            return result("unverified", "未取得两组完整观察，详见逐组原因")
        if good.point != self.point or bad.point != self.point:
            return result("unverified", "实际观察位置与预定断言不符")
        if type(good.value) is not type(self.expected) or type(bad.value) is not type(
            self.expected
        ):
            return result("unverified", "观察值类型不符")
        if not _equal(good.value, self.expected):
            return result("false_rejection", "合法对照未通过，须先核实样例及断言")
        if _equal(bad.value, self.expected):
            return result("missed", "错误对照也通过了同一断言")
        if not _equal(bad.value, self.fault):
            return result("unverified", "失败值与预定的受控错误不符")
        return result("detected", "仅错误对照在预定位置出现目标偏差")
