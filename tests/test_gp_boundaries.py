"""GP-002 仅用虚构测试数据核对覆盖率和受限代码生成。"""

import json
from typing import Literal

import pytest
from pydantic import ValidationError

from workbench.evaluation.gp_boundaries import SUITE_INSTRUCTION, LimitCase, LimitSuite
from workbench.tools.gp_workspace import _test_functions
from workbench.workflow.intent.output_schema import render_output_schema


def _cases() -> list[LimitCase]:
    return [
        *(LimitCase(kind="text", value=n, expect="keep") for n in (8, 1, 40, 41, 64)),
        LimitCase(kind="text", value=65, expect="reject"),
        LimitCase(kind="padded", value=64, expect="trim"),
        LimitCase(kind="missing", value=0, expect="reject"),
        LimitCase(kind="blank", value=3, expect="reject"),
        LimitCase(kind="null", value=0, expect="reject"),
        LimitCase(kind="number", value=7, expect="reject"),
    ]


def test_complete_suite_uses_only_restricted_test_functions() -> None:
    suite = LimitSuite(cases=_cases())
    assert not suite.gaps()
    assert LimitSuite.model_validate_json(suite.model_dump_json()) == suite
    schema = render_output_schema(LimitSuite, mode="validation")
    assert not any(n in SUITE_INSTRUCTION + schema for n in ("40", "41", "64", "65"))
    code = _test_functions(suite.lines())
    assert code.count("def test_") == 11
    assert code.count("model_validate_json(run.model_dump_json())") == 6
    assert code.count("with pytest.raises(ValidationError)") == 5
    assert "data.pop('sdk_version')" in code
    assert "sdk_version=None" in code and "sdk_version=7" in code
    assert "sdk_version=' " + "v" * 64 + " '" in code and "value.strip()" in code


def test_repeated_upper_bound_does_not_silently_restore_first_new_length() -> None:
    cases = _cases()
    cases[3] = cases[4]
    suite = LimitSuite(cases=cases)
    assert suite.gaps() == ("第5项与第4项输入重复", "缺少长度41")
    code = _test_functions(suite.lines())
    assert code.count("sdk_version='" + "v" * 64 + "'") == 2
    assert "sdk_version='" + "v" * 41 + "'" not in code


@pytest.mark.parametrize("index", range(11))
def test_each_condition_is_required_and_checks_expectations(index: int) -> None:
    cases = _cases()
    case = cases.pop(index)
    (gap,) = LimitSuite(cases=cases).gaps()
    assert gap.startswith("缺少")
    wrong: Literal["reject", "keep"] = "reject" if case.expect == "keep" else "keep"
    cases.insert(index, LimitCase(kind=case.kind, value=case.value, expect=wrong))
    suite = LimitSuite(cases=cases)
    problem, missing = suite.gaps()
    assert missing == gap
    assert problem.startswith(f"第{index + 1}项 {case.kind}({case.value}) 预期 {wrong} 与题面不符")
    expected_rejections = sum(c.expect == "reject" for c in cases)
    assert _test_functions(suite.lines()).count("pytest.raises") == expected_rejections


def test_alias_inputs_and_inconsistent_placeholders() -> None:
    cases = _cases()
    cases[8] = LimitCase(kind="blank", value=0, expect="reject")
    cases[9] = LimitCase(kind="null", value=1, expect="reject")
    cases.append(LimitCase(kind="text", value=0, expect="reject"))
    assert LimitSuite(cases=cases).gaps() == (
        "第10项占位值应为 0",
        "第12项与第9项输入重复",
        "缺少纯空白",
        "缺少null",
    )


@pytest.mark.parametrize("value", [True, "1", 1.5, -1, 258, None])
def test_strict_bounded_values(value: object) -> None:
    with pytest.raises(ValidationError):
        LimitSuite.model_validate_json(
            json.dumps({"cases": [dict(kind="text", value=value, expect="keep")]})
        )


def test_bounded_size_and_fixed_vocabulary() -> None:
    for cases in (
        [],
        _cases() * 2,
        [dict(kind="other", value=1, expect="keep")],
        [dict(kind="text", value=1, expect="keep", code="pass")],
    ):
        with pytest.raises(ValidationError):
            LimitSuite.model_validate(dict(cases=cases))
    suite = LimitSuite(cases=[LimitCase(kind="padded", value=257, expect="trim")] * 16)
    assert len(_test_functions(suite.lines())) < 14000


def test_padding_assistance_only_changes_confirmed_mismatches() -> None:
    cases = _cases()
    cases[6] = LimitCase(kind="padded", value=64, expect="keep")
    cases.append(LimitCase(kind="padded", value=68, expect="trim"))
    cases.append(LimitCase(kind="text", value=68, expect="keep"))
    initial = LimitSuite(cases=cases)
    for unrelated in (
        set(),
        {"tests/else.py::test_sdk_7_padded_64"},
        {"tests/test_gp_run.py::test_sdk_7_padded_68"},
    ):
        assert initial.correct_padding(failed_nodes=unrelated) == (initial, 0)
    dev, count = initial.correct_padding(
        failed_nodes={"tests/test_gp_run.py::test_sdk_12_padded_68"}
    )
    assert count == 1 and dev.cases[11].expect == "reject"
    assert dev.cases[6].expect == "keep" and dev.cases[-1] == initial.cases[-1]
    independent, count = initial.correct_padding(failed_nodes=None)
    assert count == 2 and independent.cases[6].expect == "trim"
    assert independent.cases[11].expect == "reject" and independent.gaps()
    assert initial.cases[6].expect == "keep" and initial.cases[11].expect == "trim"
    assert independent.correct_padding(failed_nodes=None) == (independent, 0)
