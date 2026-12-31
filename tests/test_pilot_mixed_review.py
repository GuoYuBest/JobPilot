"""同一次只读审查的失败和未核实项只能按原号查回，不能进入恢复或返修。"""

import json
from collections.abc import Callable
from unittest.mock import Mock

import pytest
import test_pilot_lifecycle as flow
from test_pilot_acceptance import _CHECK
from test_pilot_acceptance import items as items
from test_pilot_acceptance import multiple as multiple
from test_pilot_developer import _PATH
from test_pilot_lifecycle import approved as approved
from test_pilot_lifecycle import developer_project as developer_project
from test_pilot_lifecycle import developing as developing
from test_pilot_lifecycle import pilot as pilot
from test_pilot_lifecycle import roles as roles
from test_pilot_review_detail import _read_status, _reply
from test_pilot_review_detail import reviewer as reviewer
from test_pilot_supplement import _blocked, _supplement
from test_pilot_workflow import _SCOPE, _call, _retry_request

from workbench.workflow.pilot_codex import return_codex_candidate
from workbench.workflow.pilot_coverage import return_coverage_candidate
from workbench.workflow.pilot_developer import PilotDeveloperRun
from workbench.workflow.pilot_lifecycle import Deliver, Development, Repair, Verify
from workbench.workflow.pilot_native_run import PilotReviewEvidence
from workbench.workflow.pilot_review import (
    PilotReviewRetry,
    PilotReviewRun,
    claim_pilot_review,
    find_pilot_review,
    record_pilot_review_returned,
    require_pilot_audit_defect,
    verify_review_before_delivery,
)
from workbench.workflow.pilot_state import read_pilot_state
from workbench.workflow.pilot_supplement import CoverageGap, CoverageReview, record_review_note
from workbench.workflow.task_store import TaskConflictError, lock_task_store

_FAILURE = {"criterion": "A1", "path": _PATH, "summary": "第3行重复提交会覆盖已有记录"}
_GAP = {"criterion": "A2", "reason": "missing_runtime"}


def _mixed(*items: dict[str, str]) -> str:
    return "mixed | " + json.dumps(items, ensure_ascii=False, separators=(",", ":"))


@pytest.mark.parametrize(
    ("reason", "label"),
    [
        ("missing_runtime", "运行证据不足"),
        ("missing_evidence", "验收证据不足"),
        ("missing_test", "测试覆盖不足"),
        ("output_truncated", "输出截断"),
        ("tool_unavailable", "工具不可用"),
        ("evidence_unavailable", "证据不可读"),
    ],
)
def test_mixed_review_is_manual_only(
    multiple: PilotDeveloperRun,
    reviewer: Mock,
    caplog: pytest.LogCaptureFixture,
    reason: str,
    label: str,
) -> None:
    summary = _mixed(_FAILURE, _GAP | {"reason": reason})

    def review(
        task_id: str,
        *,
        run: PilotReviewRun,
        on_truncated_review: Callable[[PilotReviewEvidence], None],
        **kwargs: object,
    ) -> str:
        if reason == "output_truncated":
            on_truncated_review(PilotReviewEvidence(run, "fixture"))
        return _reply(summary)(task_id, run=run, **kwargs)

    reviewer.side_effect = review
    result = _call(multiple, checks=[_CHECK])
    assert result["status"] == "review_blocked"
    run = PilotReviewRun.model_validate(result["review"]["run"])
    saved = find_pilot_review(multiple.task_id, call_id=run.call_id)
    assert saved and saved.run == run and saved.state == "blocked"
    assert saved.block_reason is None and saved.defect is None
    assert saved.block_detail and saved.block_detail.category == "mixed"
    failure, gap = saved.block_detail.mixed
    assert (failure.criterion, failure.path, failure.summary) == ("A1", _PATH, _FAILURE["summary"])
    assert (gap.criterion, gap.reason) == ("A2", reason)
    state = read_pilot_state(multiple)
    assert state.review == saved and state.test and state.test.state == "passed"
    assert state.recovery == "manual_check" and state.repair_round == 0
    message = _read_status(multiple.task_id)
    assert all(text in message for text in ("A1", "失败", "A2", label, "人工"))
    assert "可续审" not in message
    assert _PATH not in message and _FAILURE["summary"] not in message + str(result) + caplog.text
    assert "mixed | " in reviewer.call_args.kwargs["message"]
    assert _call(multiple, checks=[_CHECK])["review"] == result["review"]
    retry = PilotReviewRetry.model_validate(_retry_request(run))
    for automatic in (False, True):
        with pytest.raises(TaskConflictError):
            claim_pilot_review(state.test.run, retry=retry, is_automatic=automatic)
    with lock_task_store() as db:
        with pytest.raises(TaskConflictError):
            require_pilot_audit_defect(db, state.test.run, run)
        with pytest.raises(TaskConflictError):
            verify_review_before_delivery(db, multiple)
    late = json.dumps(run.model_dump() | {"status": "passed", "summary": "A1,A2 | 全部核实"})
    with pytest.raises(TaskConflictError):
        record_pilot_review_returned(run, late)
    assert find_pilot_review(multiple.task_id) == saved
    reviewer.assert_called_once()


@pytest.mark.parametrize("reason", ["missing_evidence", "missing_test"])
def test_one_criterion_can_fail_and_lack_evidence(
    developing: Development, roles: tuple[Mock, Mock, Mock], reason: str
) -> None:
    verify = Verify(flow._submit(developing), flow._CHECKS, _SCOPE)
    state = _blocked(verify, roles[2], _mixed(_FAILURE | {"reason": reason}))
    assert state.review and state.review.block_detail and state.test
    (item,) = state.review.block_detail.mixed
    assert item.path == _PATH and item.reason == reason and item.criterion == "A1"
    assert state.recovery == "manual_check" and state.repair_round == 0
    gap = CoverageGap(criterion="A1", scenario="T1", action="change_test")
    with pytest.raises(TaskConflictError):
        record_review_note(
            state.review.run, CoverageReview(reference="1" * 64, gaps=(gap,)), authorized=True
        )
    with pytest.raises(TaskConflictError, match="补测只能接回当前缺覆盖的审查"):
        return_coverage_candidate(
            verify.run, state.review.run, "1" * 64, authorized=True, execution_stopped=True
        )
    with pytest.raises(TaskConflictError):
        claim_pilot_review(state.test.run, retry=_supplement(state))
    with pytest.raises(TaskConflictError):
        flow._advance(event=Repair(verify.run, True))
    with pytest.raises(TaskConflictError):
        return_codex_candidate(run=verify.run, authorized=True, execution_stopped=True)
    with pytest.raises(TaskConflictError):
        flow._advance(event=Deliver(verify.run, "1" * 40, True))
    assert flow._advance(event=verify).state == flow._query().state == state
    roles[1].assert_called_once()
    roles[2].assert_called_once()


@pytest.mark.parametrize(
    "marker", ["复核结果为 mixed | ", "复核结果为MiXeD  |  ", "复核结果为MIXED|"]
)
def test_embedded_mixed_result_cannot_pass(
    multiple: PilotDeveloperRun, reviewer: Mock, marker: str
) -> None:
    payload = _mixed(_FAILURE, _GAP).removeprefix("mixed | ")
    reviewer.side_effect = _reply("A1,A2 | " + marker + payload, status="passed")
    assert _call(multiple, checks=[_CHECK])["status"] == "review_unknown"
    original = find_pilot_review(multiple.task_id)
    assert original and original.state == "started" and original.block_reason is None
    with lock_task_store() as db, pytest.raises(TaskConflictError):
        verify_review_before_delivery(db, multiple)
    assert _call(multiple, checks=[_CHECK])["status"] == "review_unknown"
    assert find_pilot_review(multiple.task_id) == original
    reviewer.assert_called_once()


@pytest.mark.parametrize("first_blocked", [False, True])
def test_mixed_shared_location_keeps_both_criteria(
    multiple: PilotDeveloperRun, reviewer: Mock, first_blocked: bool
) -> None:
    first = _FAILURE | {"reason": "missing_test"} if first_blocked else _FAILURE
    reviewer.side_effect = _reply(_mixed(first, _FAILURE | _GAP))
    result = _call(multiple, checks=[_CHECK])
    assert result["status"] == "review_blocked"
    saved = find_pilot_review(multiple.task_id, call_id=result["review"]["run"]["call_id"])
    assert saved and saved.block_detail and saved.block_reason is None and saved.defect is None
    failure, other = saved.block_detail.mixed
    assert (failure.criterion, other.criterion) == ("A1", "A2")
    assert failure.path == other.path == _PATH
    assert failure.summary == other.summary == _FAILURE["summary"]
    assert failure.reason == ("missing_test" if first_blocked else "failed")
    assert other.reason == "missing_runtime"
    assert read_pilot_state(multiple).recovery == "manual_check"
    reviewer.assert_called_once()


def test_mixed_rejects_unbound_incomplete_and_contradictory_reports(
    multiple: PilotDeveloperRun, reviewer: Mock
) -> None:
    valid = _mixed(_FAILURE, _GAP)
    reviewer.side_effect = _reply(valid, wrong_id=True)
    assert _call(multiple, checks=[_CHECK])["status"] == "review_unknown"
    original = find_pilot_review(multiple.task_id)
    assert original and original.state == "started"
    run = original.run
    invalid = [
        valid[:-1],
        valid.replace('"criterion":"A1"', '"criterion":"A1","criterion":"A1"'),
        _mixed(_FAILURE),
        _mixed(_FAILURE, _GAP | {"criterion": "A3"}),
        _mixed(_FAILURE, _GAP | {"criterion": "A1"}),
        _mixed(_FAILURE, _GAP | {"reason": "unconfirmed"}),
        _mixed(_FAILURE, _GAP | {"reason": "passed"}),
        _mixed(_FAILURE | {"path": "../other.py"}, _GAP),
        _mixed(_FAILURE | {"summary": "密钥=fixture"}, _GAP),
        _mixed(_FAILURE | {"reason": "passed"}, _GAP),
        _mixed(_FAILURE | {"other": "fixture"}, _GAP),
        _mixed({"criterion": "A1", "path": _PATH}, _GAP),
        _mixed({"criterion": "A1", "reason": "passed"}, _GAP),
    ]
    cases = [("blocked", summary) for summary in invalid]
    cases.extend([("passed", valid), ("passed", "A1,A2 | " + valid), ("defects", valid)])
    for status, summary in cases:
        report = json.dumps(run.model_dump() | {"status": status, "summary": summary})
        with pytest.raises(ValueError):
            record_pilot_review_returned(run, report)
        assert find_pilot_review(run.task_id) == original
    assert _call(multiple, checks=[_CHECK])["status"] == "review_unknown"
    reviewer.assert_called_once()
    # 由原宿主核实同一调用后签收，另一项明确通过也不能放行整轮。
    partial = _mixed(_FAILURE | {"reason": "missing_test"}, {"criterion": "A2", "reason": "passed"})
    report = json.dumps(run.model_dump() | {"status": "blocked", "summary": partial})
    saved = record_pilot_review_returned(run, report)
    assert saved.state == "blocked" and saved.block_reason is None and saved.block_detail
    assert saved.block_detail.mixed[1].reason == "passed"
    assert read_pilot_state(multiple).recovery == "manual_check"
