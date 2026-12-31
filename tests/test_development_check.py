"""送验前决策的隔离对照。正式写入与调用次数另在工作流测试中核对。"""

from pathlib import Path

import pytest
from pydantic import ValidationError

from workbench.agents.development_check import Counterexample, SelfCheck
from workbench.models.codex_workspace import read_native_role_definition

_ROOT = Path(__file__).resolve().parents[1]
_LIMIT = Counterexample(case_id="exactly_eight", assumption_id="truncate_at_limit")
_EMPTY = Counterexample(case_id="empty_label", assumption_id="empty_is_visible")
_PROGRESS = Counterexample(case_id="progress", assumption_id="any_result_is_complete")
_MISSING = Counterexample(case_id="missing", assumption_id="any_result_is_complete")


def _local(**changes: object) -> SelfCheck:
    return SelfCheck.model_validate(
        {
            "source": "self_check",
            "is_paused": False,
            "has_unknown_effect": False,
            "impact": "local",
            "current": _LIMIT,
            "previous": None,
            "has_new_evidence": True,
        }
        | changes
    )


def test_development_instructions_reach_the_same_decision_guide() -> None:
    direct = (_ROOT / "AGENTS.md").read_text("utf-8")
    _, native = read_native_role_definition("pilot_developer")
    for instructions in (direct, native["developer_instructions"]):
        assert "workbench/agents/README.md" in instructions
        assert "送验前自主纠错" in instructions
        assert "有新证据的局部问题自行修正" in instructions
        assert "在下一次同类修改前停写复评" in instructions
        assert "暂停保留现场，结果未知只查原件" in instructions
    guide = (_ROOT / "workbench/agents/README.md").read_text("utf-8")
    section = guide.split("## 送验前自主纠错\n", 1)[1].split("\n## ", 1)[0]
    assert "[自检辅助](development_check.py)" in section
    assert "SelfCheck.advise()" in section
    for term in ("首次失败", "正反例", "复验结果", "停写点", "内部重做耗时"):
        assert term in section
    _, manager = read_native_role_definition("pilot_manager")
    prompt = manager["developer_instructions"]
    for term in ("实际行为变化", "最高档", "微小维护", "一般开发", "高风险", "后端签收条件"):
        assert term in prompt
    assert "不得降级" in prompt and "不能替代独立预审" in prompt


def test_local_failure_and_distinct_cause_keep_their_own_evidence() -> None:
    # L1、L3 用两个独立开关注入截断边界与空值错误，记录建议后的实际样例输出。
    samples = ("1234567", "12345678", "123456789", "")
    correct = ("1234567", "12345678", "12345678…", "—")
    fixes: list[str] = []

    def render(value: str) -> str:
        if not value and _EMPTY.case_id in fixes:
            return "—"
        limit = 8 if _LIMIT.case_id in fixes else 7
        return value[:8] + "…" if len(value) > limit else value

    observed = [tuple(map(render, samples))]
    for check in (_local(), _local(previous=_LIMIT, current=_EMPTY)):
        assert check.current is not None
        if check.advise() == "correct_and_recheck":
            fixes.append(check.current.case_id)
        observed.append(tuple(map(render, samples)))

    assert observed == [
        ("1234567", "12345678…", "12345678…", ""),
        (*correct[:3], ""),
        correct,
    ]
    assert fixes == ["exactly_eight", "empty_label"]


@pytest.mark.parametrize(
    ("facts", "expected"),
    [
        pytest.param({"has_new_evidence": False}, "investigate", id="L2-no-basis"),
        pytest.param({"current": None}, "investigate", id="missing-failure"),
        pytest.param({"impact": "unknown"}, "investigate", id="unknown-scope"),
        pytest.param({"impact": "design"}, "reassess", id="first-critical-impact"),
        pytest.param(
            {"previous": _LIMIT, "has_new_evidence": False}, "investigate", id="duplicate"
        ),
        pytest.param({"previous": _LIMIT}, "correct_and_recheck", id="same-case-new-evidence"),
        pytest.param({"previous": _PROGRESS, "current": _MISSING}, "reassess", id="R1"),
        pytest.param(
            {"previous": _PROGRESS, "current": _MISSING, "has_unknown_effect": True},
            "verify_original",
            id="R2",
        ),
        pytest.param({"is_paused": True}, "preserve", id="R3"),
        pytest.param({"source": "formal"}, "check_receipt", id="R4-host-only"),
        pytest.param({"source": "preflight"}, "check_preflight", id="before-claim"),
        pytest.param({"source": "unknown"}, "verify_original", id="missing-receipt"),
        pytest.param(
            {"source": "formal", "has_unknown_effect": True}, "verify_original", id="unsettled"
        ),
        pytest.param(
            {"source": "formal", "previous": _PROGRESS, "current": _MISSING},
            "check_receipt",
            id="signed-not-local",
        ),
    ],
)
def test_next_action(facts: dict[str, object], expected: str) -> None:
    check = _local(**facts)
    before = check.model_dump()
    assert check.advise() == expected
    assert check.model_dump() == before


@pytest.mark.parametrize("source", ["self_check", "unknown", "formal", "preflight"])
def test_pause_preserves_even_with_unverified_effect_or_new_evidence(source: str) -> None:
    for unknown in (False, True):
        check = _local(source=source, is_paused=True, has_unknown_effect=unknown)
        assert check.advise() == "preserve"


@pytest.mark.parametrize(
    "facts",
    [
        {"source": "passed"},
        {"is_paused": "false"},
        {"has_new_evidence": 1},
        {"authorized": True},
        {"current": {"case_id": "", "assumption_id": "A"}},
        {"previous": {"case_id": "C", "assumption_id": " "}},
    ],
)
def test_invalid_observation_cannot_suggest_a_correction(facts: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        _local(**facts)
    with pytest.raises(ValidationError):
        SelfCheck.model_validate({"source": "self_check"})
