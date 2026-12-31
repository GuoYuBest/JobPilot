"""独立预期基于批准两项的反例，断言值来自需求，不调用受测判断计算。"""

import pytest
from pydantic import ValidationError

from workbench.agents.check_effectiveness import BusinessAssertion, Reading, Unavailable

_POINT = "read.state"
_STATE = BusinessAssertion(point=_POINT, expected="blocked", fault="failed")
_GOOD = Reading(point=_POINT, value="blocked")
_BAD = Reading(point=_POINT, value="failed")


@pytest.mark.parametrize(
    "first,second,expected",
    [
        (_GOOD, _BAD, "detected"),
        (_GOOD, _GOOD, "missed"),
        (_BAD, _BAD, "false_rejection"),
        (_BAD, _GOOD, "false_rejection"),
        (_GOOD, Reading(point=_POINT, value="passed"), "unverified"),
        (Reading(point="source", value="blocked"), _BAD, "unverified"),
        (_GOOD, Reading(point="write.state", value="failed"), "unverified"),
        (_GOOD, Reading(point=_POINT, value=1), "unverified"),
        (_GOOD, None, "unverified"),
        (None, _BAD, "unverified"),
    ],
)
def test_frozen_point_and_values(
    first: Reading | None, second: Reading | None, expected: str
) -> None:
    result = _STATE.compare(first, second)
    assert result.verdict == expected and result.reason
    assert result.assertion == _STATE
    assert result.control == (first or Unavailable(point=_POINT, reason="缺少回执"))
    assert result.variant == (second or Unavailable(point=_POINT, reason="缺少回执"))


@pytest.mark.parametrize(
    "reason", ["fixture_error", "tool_exit", "timeout", "missing_dependency", "missing_receipt"]
)
def test_setup_or_tool_failure_never_counts(reason: str) -> None:
    issue = Unavailable(point="prepare", reason=reason)
    for first, second in ((issue, _BAD), (_GOOD, issue), (_BAD, issue)):
        result = _STATE.compare(first, second)
        assert result.verdict == "unverified"
        assert result.control == first and result.variant == second
    early = Unavailable(point="write.state", reason="写入失败，未到达回读")
    assert _STATE.compare(_GOOD, early).variant == early
    assert _STATE.compare(_GOOD, early).verdict == "unverified"


def test_unconfirmed_consumer_cannot_be_inferred_from_response() -> None:
    response = Reading(point="response", value="ok")
    assert _STATE.compare(response, response).verdict == "unverified"
    pending = Unavailable(point=_POINT, reason="只有文档约定，未核实运行时的回读位置")
    record = _STATE.compare(_GOOD, pending)
    assert record.verdict == "unverified" and record.variant == pending


def test_case_must_be_discriminating_and_typed() -> None:
    for fields in (
        {"point": " ", "expected": "blocked", "fault": "failed"},
        {"point": "writes", "expected": 1, "fault": 1},
        {"point": "writes", "expected": 1, "fault": False},
    ):
        with pytest.raises(ValidationError):
            BusinessAssertion.model_validate(fields)
    with pytest.raises(ValidationError):
        _STATE.point = "write.state"
    check = BusinessAssertion(point="writes", expected=1, fault=2)
    assert (
        check.compare(Reading(point="writes", value=True), Reading(point="writes", value=2)).verdict
        == "unverified"
    )
