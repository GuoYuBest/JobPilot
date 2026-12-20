"""用虚构的多轮开发快照核对回执原文和证据归属。"""

import json

import pytest
from test_development import (
    _AUDIT,
    _BACKEND_TASK,
    _DOCUMENT,
    _LOCATION,
    _PASSED,
    _completed,
    _decision,
    _defects,
    _development_plan,
)

from workbench.agents import Role
from workbench.agents.role_agents import RolePhase
from workbench.capture.feedback import project_feedback
from workbench.capture.session import alias
from workbench.tools.execution_evidence import VerificationEvidence
from workbench.tools.tool_cache import ReadQuality, ReadStats
from workbench.workflow.intent import ExecutionReport, ReviewReport, TaskBreakdown
from workbench.workflow.intent.dispatch import DispatchRun
from workbench.workflow.intent.intent_recognition import IntentDecision
from workbench.workflow.intent.task_state import RepairBatch, TaskState
from workbench.workflow.intent.work_plan import IndependentTestReport, RequirementAnalysis


def _call(index: int) -> str:
    return f"{index:032x}"


def _run(index: int, phase: RolePhase, number: int | None = None) -> DispatchRun:
    role = Role.PROJECT_MANAGER
    proof = None
    if phase in ("task", "repair"):
        role = Role.BACKEND_DEVELOPER
        proof = VerificationEvidence(
            changes=1,
            changed_paths=(f"backend/private_change_{index}.py",),
            tests_passed=1,
            verified_targets=("tests/test_private_self.py",),
        )
    elif phase == "test":
        role = Role.TEST_ENGINEER
        proof = (
            VerificationEvidence(has_test_failure=True, failed=1)
            if index == 5
            else VerificationEvidence(tests_passed=4, verified_targets=("tests/test_private.py",))
        )
    elif phase == "review":
        role = Role.CODE_REVIEWER
        proof = VerificationEvidence(diff_read=True, review_complete=True)
    return DispatchRun.from_metrics(
        role,
        phase,
        number,
        {"model": "private-model"},
        (0, 0),
        (0, 1),
        None,
        proof=proof,
        agent_call_id=_call(index),
        read_stats=ReadStats(cold=1),
        read_quality=ReadQuality(observed=1, repeated=0, complete=0, truncated=1),
    )


@pytest.fixture
def completed_state() -> TaskState:
    backend = Role.BACKEND_DEVELOPER
    plan = _development_plan(_BACKEND_TASK, {**_BACKEND_TASK, "title": "配置", "dependsOn": [1]})
    dev = ExecutionReport.model_validate_json(_completed("private-dev", root_cause=None))
    fix = ExecutionReport.model_validate_json(
        _completed("private-fix", root_cause="private-cause", locations=[_LOCATION])
    )
    passed = IndependentTestReport.model_validate_json(_PASSED)
    return TaskState(
        status="completed",
        decision=IntentDecision.model_validate_json(_decision("execution", backend)),
        document=RequirementAnalysis.model_validate_json(json.dumps(_DOCUMENT)).to_document(),
        breakdown=TaskBreakdown.model_validate_json(plan),
        reports=(dev, dev, passed),
        review=ReviewReport.model_validate_json(_AUDIT),
        repair_rounds=2,
        batches=(
            RepairBatch(
                passed_tests=(),
                finding=IndependentTestReport.model_validate_json(_defects(2)),
                fixes=(fix,),
            ),
            RepairBatch(
                passed_tests=(passed,),
                finding=ReviewReport.model_validate_json(_defects(2, 1, 2, review=True)),
                fixes=(fix, fix),
            ),
        ),
        dispatch_runs=(
            _run(1, "document"),
            _run(2, "breakdown"),
            _run(3, "task", 1),
            _run(4, "task", 2),
            _run(5, "test", 3),
            _run(6, "repair", 2),
            _run(7, "test", 3),
            _run(8, "review"),
            _run(9, "repair", 1),
            _run(10, "repair", 2),
            _run(11, "test", 3),
            _run(12, "review"),
        ),
    )


def test_feedback_links_only_the_affected_development_calls(completed_state: TaskState) -> None:
    data = project_feedback(completed_state, start=0)
    assert data["delivery_gap"] is None and data["receipts_matched"] is True
    assert "label" not in data
    receipts, fixes = data["receipts"], data["corrections"]
    assert isinstance(receipts, list) and isinstance(fixes, list)
    assert [row["call"] for row in receipts] == [alias(_call(i)) for i in range(3, 13)]
    assert [row["agent_call_id"] for row in receipts] == [_call(i) for i in range(3, 13)]
    assert [row["message"] for row in receipts] == [
        report.message for _, report in completed_state.saved_reports()
    ]
    assert [row["round"] for row in receipts] == [0, 0, 0, 1, 1, 1, 2, 2, 2, 2]
    assert receipts[0]["read_quality"]["truncated"] == 1
    assert receipts[0]["proof"]["changed_paths"] == ["backend/private_change_3.py"]
    assert receipts[0]["proof"]["verified_targets"] == ["tests/test_private_self.py"]
    assert receipts[0]["handoff"]["root_cause"] is None
    assert receipts[2]["defects"] == json.loads(_defects(2))["defects"]
    assert receipts[5]["defects"] == json.loads(_defects(2, 1, 2, review=True))["defects"]
    assert not receipts[2]["passed"] and receipts[2]["proof"]["has_test_failure"]
    assert receipts[-2]["passed"] and receipts[-2]["proof"]["tests_passed"] == 4
    assert receipts[-1]["review"] == "completed" and receipts[-1]["proof"]["review_complete"]
    assert all(receipts[i]["has_root_cause"] for i in (3, 6, 7))
    assert receipts[3]["handoff"] == {
        "change": "按城市筛选并保持接口兼容",
        "verification": "模拟城市和无匹配用例通过",
        "passed": True,
        "root_cause": "private-cause",
        "locations": [_LOCATION],
    }
    assert len(fixes) == 3
    for fix, (task, first, previous, finding, repair, count) in zip(
        fixes, [(2, 4, 4, 5, 6, 1), (1, 3, 3, 8, 9, 1), (2, 4, 6, 8, 10, 2)], strict=True
    ):
        assert fix["task_id"] == task and len(fix["defects"]) == count
        assert fix["original_call"] == alias(_call(first))
        assert fix["previous_call"] == alias(_call(previous))
        assert fix["finding_call"] == alias(_call(finding))
        assert fix["repair_call"] == alias(_call(repair))
        assert fix["finding_phase"] == ("test" if finding == 5 else "review")
        assert fix["defects"] == [
            d for d in receipts[finding - 3]["defects"] if d["task_id"] == task
        ]
    payload = json.dumps(data, ensure_ascii=False)
    assert "private-model" not in payload and "reuse_review" not in payload
    assert _call(1) not in payload and _call(2) not in payload


def test_resume_does_not_duplicate_prior_receipts(completed_state: TaskState) -> None:
    all_data = project_feedback(completed_state, start=0)
    prior, corrections = all_data["receipts"], all_data["corrections"]
    assert isinstance(prior, list) and isinstance(corrections, list)
    for start in range(13):
        data = project_feedback(completed_state, start=start)
        assert data["receipts"] == prior[max(0, start - 2) :]
        assert data["corrections"] == [
            c for c, index in zip(corrections, (6, 9, 10), strict=True) if index > start
        ]
    with pytest.raises(ValueError):
        project_feedback(completed_state, start=-1)


def test_missing_calls_never_borrow_an_earlier_fix(completed_state: TaskState) -> None:
    runs = list(completed_state.dispatch_runs)
    runs[5] = runs[5].model_copy(update={"agent_call_id": None})
    state = completed_state.model_copy(update={"dispatch_runs": tuple(runs)})
    data = project_feedback(state, start=0)
    assert not data["receipts_matched"]
    rows = data["receipts"]
    assert isinstance(rows, list) and rows[3]["proof"]["changed_paths"] is None
    assert rows[3]["proof"]["verified_targets"] is None
    assert rows[3]["call"] is None and rows[3]["agent_call_id"] is None
    assert rows[3]["message"] is None and rows[3]["handoff"] is None
    fixes = data["corrections"]
    assert isinstance(fixes, list) and [fix["task_id"] for fix in fixes] == [1]


def test_missing_finding_call_keeps_only_task_references(completed_state: TaskState) -> None:
    runs = list(completed_state.dispatch_runs)
    runs[7] = runs[7].model_copy(update={"agent_call_id": None})
    state = completed_state.model_copy(update={"dispatch_runs": tuple(runs)})
    data = project_feedback(state, start=7)
    rows = data["receipts"]
    assert isinstance(rows, list) and rows[0]["message"] is None
    assert rows[0]["defects"] == [{"task_id": n} for n in (2, 1, 2)]
    assert not data["receipts_matched"] and data["corrections"] == []


def test_blocked_repair_has_no_root_cause_or_success_label(completed_state: TaskState) -> None:
    blocked = ExecutionReport(status="blocked", message="private", reuse_review=None, handoff=None)
    batch = completed_state.batches[0].model_copy(update={"fixes": (blocked,)})
    state = TaskState(
        decision=completed_state.decision,
        document=completed_state.document,
        breakdown=completed_state.breakdown,
        reports=completed_state.reports[:2],
        dispatch_runs=completed_state.dispatch_runs[:6],
        status="blocked",
        batches=(batch,),
    )
    data = project_feedback(state, start=5)
    assert data["delivery_gap"] == "repair" and "label" not in data
    rows = data["receipts"]
    assert isinstance(rows, list) and len(rows) == 1
    assert rows[0]["status"] == "blocked" and rows[0]["has_root_cause"] is False
    assert rows[0]["message"] == "private" and rows[0]["handoff"] is None


@pytest.mark.parametrize(
    "bad_field", [{"task_id": 1}, {"role": Role.TEST_ENGINEER}, {"phase": "task"}]
)
def test_mismatched_history_drops_associations(
    completed_state: TaskState, bad_field: dict[str, object]
) -> None:
    runs = list(completed_state.dispatch_runs)
    runs[5] = runs[5].model_copy(update=bad_field)
    state = completed_state.model_copy(update={"dispatch_runs": tuple(runs)})
    data = project_feedback(state, start=6)
    assert not data["receipts_matched"] and data["receipts"] == [] and data["corrections"] == []


def test_partial_and_unconfirmed_work_is_not_evidence(completed_state: TaskState) -> None:
    unconfirmed = VerificationEvidence(
        is_confirmed=False, changes=1, changed_paths=("backend/private_unconfirmed.py",)
    )
    runs = list(completed_state.dispatch_runs[:4])
    runs[2] = runs[2].model_copy(update={"proof": unconfirmed})
    runs[3] = runs[3].model_copy(update={"proof": None, "standard_tools": False})
    state = completed_state.model_copy(
        update={
            "dispatch_runs": tuple(runs),
            "status": "unconfirmed",
            "stop_reason": "agent_error",
            "reports": completed_state.reports[:2],
            "review": None,
            "batches": (),
            "repair_rounds": 0,
        }
    )
    result = project_feedback(state, start=0)
    assert result["delivery_gap"] == "testing" and "label" not in result
    receipts = result["receipts"]
    assert isinstance(receipts, list)
    assert receipts[0]["proof"] == {"is_confirmed": False} and receipts[1]["proof"] is None
    interrupted = state.model_copy(update={"dispatch_runs": (*runs, _run(5, "test", 3))})
    assert not project_feedback(interrupted, start=0)["receipts_matched"]
