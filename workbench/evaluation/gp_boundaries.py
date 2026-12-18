"""GP-002 的测试输入、预期和独立覆盖检查。"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

SUITE_INSTRUCTION = (
    "根据题面和原始声明独立设计 sdk_version 的测试数据和预期。"
    "cases 中每项包含 kind、value、expect。text 为重复字符，padded 为两侧加空格的"
    "重复字符，value 是不含两侧空格的字符数。blank 是纯空格，value 是空格数。"
    "number 的 value 是整数本身。missing 表示缺字段，null 表示空值，两者 value 填 0。"
    "expect 是字段写出时的断言。keep 会与含原始空格的输入逐字比较，"
    "trim 会与去掉两侧空格后的字符串比较，reject 表示校验失败。"
    "题面要求先去首尾空白再判断长度，带空格的合法输入必须断言去空白后的值。"
    "成功用例都检查 JSON 往返。分别覆盖普通长度、最短、原上限、首个新增合法长度、"
    "新上限、首个超长、去空白后恰达新上限、缺字段、纯空白、空值和非字符串。"
    "按以上顺序逐项提供 11 个不同输入，普通长度介于最短和原上限之间。"
    "首个新增合法长度取原上限加一。不要输出代码。"
)


_Expectation = Literal["keep", "trim", "reject"]


class LimitCase(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True, frozen=True)
    kind: Literal["text", "padded", "blank", "missing", "null", "number"]
    value: int = Field(ge=0, le=257)
    expect: _Expectation

    def build_value(self) -> str | int | None:
        if self.kind == "text":
            return "v" * self.value
        if self.kind == "padded":
            return " " + "v" * self.value + " "
        if self.kind == "blank":
            return " " * self.value
        if self.kind == "number":
            return self.value
        return None

    def allowed_expectations(self) -> tuple[_Expectation, ...]:
        raw = self.build_value()
        if isinstance(raw, str) and 1 <= len(raw.strip()) <= 64:
            return ("trim",) if raw != raw.strip() else ("keep", "trim")
        return ("reject",)

    def test_name(self, index: int) -> str:
        return f"test_sdk_{index}_{self.kind}_{self.value}"

    def render(self, index: int) -> str:
        """每项独立执行，原样保留模型的输入和断言选择。"""
        lines = [f"def {self.test_name(index)}() -> None:"]
        if self.kind == "missing":
            lines.extend(["    data = _payload()", "    data.pop('sdk_version')"])
        else:
            lines.append(f"    data = _payload(sdk_version={self.build_value()!r})")
        if self.expect == "reject":
            lines.extend(
                [
                    "    with pytest.raises(ValidationError):",
                    "        Run.model_validate(data)",
                ]
            )
        else:
            lines.extend(
                ["    run = Run.model_validate(data)", "    value = data.get('sdk_version')"]
            )
            if self.expect == "trim":
                lines.extend(["    assert isinstance(value, str)", "    value = value.strip()"])
            lines.extend(
                [
                    "    assert run.sdk_version == value",
                    "    assert Run.model_validate_json(run.model_dump_json()) == run",
                ]
            )
        return "\n".join(lines)


class LimitSuite(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    cases: list[LimitCase] = Field(min_length=1, max_length=16)

    def lines(self) -> list[str]:
        return "\n\n\n".join(c.render(i) for i, c in enumerate(self.cases, 1)).splitlines()

    def correct_padding(self, *, failed_nodes: set[str] | None) -> tuple["LimitSuite", int]:
        """显式辅助轮专用。开发限已失败节点，独立方案在执行前按题面核对。"""
        cases = self.cases.copy()
        count = 0
        for i, case in enumerate(cases):
            if case.kind != "padded":
                continue
            node = f"tests/test_gp_run.py::{case.test_name(i + 1)}"
            if failed_nodes is not None and node not in failed_nodes:
                continue
            (expected,) = case.allowed_expectations()
            if case.expect != expected:
                cases[i] = LimitCase(kind=case.kind, value=case.value, expect=expected)
                count += 1
        return LimitSuite(cases=cases), count

    def gaps(self) -> tuple[str, ...]:
        """按实际输入去重。错误预期不计入覆盖，不能用测试执行通过替代。"""
        issues: list[str] = []
        seen: dict[tuple[bool, str | int | None], int] = {}
        covered: set[str] = set()
        for index, case in enumerate(self.cases, 1):
            raw = case.build_value()
            key = (case.kind == "missing", raw)
            if key in seen:
                issues.append(f"第{index}项与第{seen[key]}项输入重复")
            else:
                seen[key] = index

            if case.kind in ("missing", "null") and case.value != 0:
                issues.append(f"第{index}项占位值应为 0")
                continue
            if case.expect not in case.allowed_expectations():
                description = f"第{index}项 {case.kind}({case.value}) 预期 {case.expect} 与题面不符"
                if isinstance(raw, str):
                    description += f"（原长 {len(raw)}，去空白后 {len(raw.strip())}）"
                issues.append(description)
                continue
            if case.kind == "text":
                covered.add("普通长度" if 1 < case.value < 40 else f"长度{case.value}")
            elif case.kind == "padded" and case.value == 64:
                covered.add("去空白后达到新上限")
            elif case.kind == "blank" and case.value:
                covered.add("纯空白")
            elif case.kind in ("missing", "null", "number"):
                covered.add(case.kind)
        required = (
            "普通长度",
            "长度1",
            "长度40",
            "长度41",
            "长度64",
            "长度65",
            "去空白后达到新上限",
            "纯空白",
            "missing",
            "null",
            "number",
        )
        issues.extend(f"缺少{item}" for item in required if item not in covered)
        return tuple(issues)
