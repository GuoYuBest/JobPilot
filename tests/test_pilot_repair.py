"""同号原生返修的总控交接、隔离独测与回执持久化回归。"""

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from subprocess import TimeoutExpired
from threading import Event
from unittest.mock import Mock

import pytest
from test_pilot_developer import (
    _CHECKS,
    _OTHER,
    _PATH,
    _TASK_ID,
    _claim_test,
    _commit_file,
    _complete,
    _pass_test,
    _ready_test_worktree,
    _status,
    _test_report,
)
from test_pilot_developer import developer_project as developer_project

from workbench.agents.pilot import PilotDecision
from workbench.agents.pilot_tester import PilotTestResult
from workbench.workflow import entry
from workbench.workflow.pilot_developer import PilotDeveloperRun
from workbench.workflow.pilot_repair import PilotRepairLimitError
from workbench.workflow.pilot_test_checks import PilotApprovedCheck, open_pilot_test_checks
from workbench.workflow.pilot_tester import PilotTesterRun
from workbench.workflow.task_store import TaskConflictError

_REPAIR = PilotDecision(task_id=_TASK_ID, action="repair", reason="模拟，总控批准返修")
_STOP = PilotDecision(task_id=_TASK_ID, action="stop", reason="模拟，总控决定停止")
_DIAGNOSIS = f"{_PATH} 的验收断言与已批准行为不符"
_APPROVED_CHECKS = (
    PilotApprovedCheck(_CHECKS[0], "frontend_tests"),
    PilotApprovedCheck(_CHECKS[1], "frontend_types"),
)
_FAILED = (
    PilotTestResult(check_id=_CHECKS[0], outcome="failed"),
    PilotTestResult(check_id=_CHECKS[1], outcome="passed"),
)


def _register_checks(root: Path, run: PilotTesterRun) -> None:
    # 信箱和 Git 仓库均使用该测试的隔离目录。检查工具结果由夹具模拟。
    (root / ".git/info/exclude").write_text("/output/temp/*\n", encoding="utf-8")
    with open_pilot_test_checks(run, _APPROVED_CHECKS) as session:
        assert session.name


def _record_failed(run: PilotTesterRun) -> None:
    entry.record_pilot_tester_stage(
        run=run,
        status="failed",
        execution_stopped=True,
        report_origin_verified=True,
        report=_test_report(run, status="failed", results=[item.model_dump() for item in _FAILED]),
        verified_results=_FAILED,
    )


def _first_test(root: Path, *, register_checks: bool = True) -> PilotTesterRun:
    run = _claim_test(_ready_test_worktree(root))
    if register_checks:
        _register_checks(root, run)
    entry.record_pilot_tester_stage(run=run, status="started")
    return run


def _review(
    run: PilotTesterRun, *, execution_stopped: bool = True, authorized: bool = True
) -> PilotDecision:
    return entry.review_pilot_test_failure(
        test_run=run,
        diagnosis=_DIAGNOSIS,
        execution_stopped=execution_stopped,
        authorized=authorized,
    )


def _claim_repair(run: PilotTesterRun, decision: PilotDecision = _REPAIR) -> PilotDeveloperRun:
    return entry.claim_pilot_repair(
        decision=decision, test_run=run, authorized=True, role_available=True
    )


def _publish_repair(root: Path, run: PilotDeveloperRun, fixed_text: str) -> None:
    entry.record_pilot_developer_stage(run=run, status="started")
    (root / _PATH).write_text(fixed_text, encoding="utf-8")
    _status(run, "ready")


@pytest.mark.parametrize("verified_delivery", [True, False])
def test_pilot_repairs_failed_candidate_and_checks_delivery_tree(
    developer_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    verified_delivery: bool,
) -> None:
    failed = _first_test(developer_project)
    _record_failed(failed)
    invoke = Mock(return_value=_REPAIR)
    monkeypatch.setattr(entry, "_invoke_pilot", invoke)
    assert _review(failed) == _REPAIR
    invoke.assert_called_once()
    assert invoke.call_args.kwargs["task_id"] == invoke.call_args.kwargs["planning_request_id"]
    assert invoke.call_args.kwargs["task_id"] == _TASK_ID
    assert invoke.call_args.kwargs["allowed_actions"] == frozenset({"repair", "stop"})
    review = invoke.call_args.kwargs["repair"]
    assert review.test_run == failed
    assert review.round_number == 1
    assert review.failed_check_ids == (_FAILED[0].check_id,)

    with pytest.raises(TaskConflictError):
        _claim_repair(failed, _REPAIR.model_copy(update={"reason": "伪造的总控决定"}))
    assert entry.find_pilot_repair_history(task_id=_TASK_ID)[0].state == "approved"
    fixed = entry.claim_pilot_repair(test_run=failed, authorized=True, role_available=True)
    invoke.assert_called_once()
    assert fixed.task_id == failed.task_id
    assert fixed.call_id != failed.developer_call_id
    assert entry.find_pilot_developer_run(task_id=_TASK_ID) == fixed
    assert entry.find_pilot_tester_run(task_id=_TASK_ID) is None
    with pytest.raises(TaskConflictError):
        _claim_repair(failed)
    with pytest.raises(TaskConflictError):
        _record_failed(failed)

    _publish_repair(developer_project, fixed, "corrected candidate")
    with pytest.raises((TaskConflictError, ValueError)):
        entry.claim_pilot_tester(
            developer_run=fixed, check_ids=(_CHECKS[1],), authorized=True, role_available=True
        )
    retest = _claim_test(fixed)
    assert retest.task_id == failed.task_id
    assert retest.developer_call_id == fixed.call_id
    assert retest.call_id != failed.call_id
    assert retest.candidate_tree != failed.candidate_tree
    replacement = PilotApprovedCheck(_CHECKS[0], "frontend_build")
    with (
        pytest.raises((TaskConflictError, ValueError)),
        open_pilot_test_checks(retest, (replacement, _APPROVED_CHECKS[1])),
    ):
        pytest.fail("同名检查不得更换宿主操作")
    _register_checks(developer_project, retest)
    entry.record_pilot_tester_stage(run=retest, status="started")
    _pass_test(retest)
    delivery = _commit_file(
        developer_project, _PATH, "corrected candidate" if verified_delivery else "wrong candidate"
    )
    if verified_delivery:
        _complete(fixed, delivery)
    else:
        with pytest.raises(ValueError, match="候选树"):
            _complete(fixed, delivery)

    (archived,) = entry.find_pilot_repair_history(task_id=_TASK_ID)
    assert archived.test_run == failed and archived.results == _FAILED
    assert archived.round_number == 1 and archived.repair_call_id == fixed.call_id
    assert archived.state == "claimed"
    current = entry.find_pilot_tester_run(task_id=_TASK_ID)
    assert current is not None and current.run == retest and current.state == "passed"
    log_text = (tmp_path / "llm.jsonl").read_text("utf-8")
    events = [json.loads(line) for line in log_text.splitlines()]
    assert {item["request_id"] for item in events} == {_TASK_ID}
    assert [item["event"] for item in events].count("pilot.repair.1.claimed") == 1
    assert "request.started" not in {item["event"] for item in events}
    assert _DIAGNOSIS not in log_text and failed.call_id not in log_text


@pytest.mark.parametrize("action", ["repair", "develop"])
def test_pilot_repair_model_call_stays_in_original_request_and_filters_actions(
    developer_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    run = _first_test(developer_project)
    _record_failed(run)
    # 运行实际入口和日志边界，仅模拟调用供应商的会话及响应。
    monkeypatch.setattr(entry, "agent_session", Mock(return_value=nullcontext()))
    monkeypatch.setattr(entry, "get_agent", Mock(return_value=object()))
    candidate = _REPAIR.model_copy(update={"action": action})
    invoke_role = Mock(return_value=candidate.model_dump_json())
    monkeypatch.setattr(entry, "invoke_role", invoke_role)
    if action == "repair":
        assert _review(run) == candidate
    else:
        with pytest.raises(ValueError, match="动作"):
            _review(run)
    invoke_role.assert_called_once()
    assert invoke_role.call_args.kwargs["request_id"] == _TASK_ID
    repair_context = invoke_role.call_args.kwargs["material"]["repair_review"]
    assert repair_context == {
        "round": 1,
        "failed_check_ids": (_FAILED[0].check_id,),
        "verified_defect": _DIAGNOSIS,
    }
    raw_events = (tmp_path / "llm.jsonl").read_text("utf-8")
    rows = [json.loads(line) for line in raw_events.splitlines()]
    event_names = [row["event"] for row in rows]
    assert {row["request_id"] for row in rows} == {_TASK_ID}
    assert "request.started" not in event_names
    assert "request.resumed" in event_names and "pilot.repair.reviewing" in event_names
    assert _DIAGNOSIS not in raw_events


@pytest.mark.parametrize("verified_failure", [True, False])
def test_pilot_stops_after_three_repair_rounds(
    developer_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    verified_failure: bool,
) -> None:
    invoke = Mock(return_value=_REPAIR)
    monkeypatch.setattr(entry, "_invoke_pilot", invoke)
    run = _first_test(developer_project)
    _record_failed(run)
    sources = []
    calls = []
    for round_number in range(1, 4):
        sources.append(run)
        assert _review(run) == _REPAIR
        fixed = _claim_repair(run)
        calls.append(fixed.call_id)
        _publish_repair(developer_project, fixed, f"candidate after repair {round_number}")
        run = _claim_test(fixed)
        _register_checks(developer_project, run)
        entry.record_pilot_tester_stage(run=run, status="started")
        if round_number < 3 or verified_failure:
            _record_failed(run)
        else:
            entry.record_pilot_tester_stage(run=run, status="failed", execution_stopped=True)
    with pytest.raises(PilotRepairLimitError if verified_failure else TaskConflictError):
        _review(run)
    assert invoke.call_count == 3
    history = entry.find_pilot_repair_history(task_id=_TASK_ID)
    assert [item.round_number for item in history] == [1, 2, 3]
    assert [item.test_run for item in history] == sources
    assert [item.results for item in history] == [_FAILED] * 3
    assert [item.repair_call_id for item in history] == calls
    assert len({item.call_id for item in (*sources, run)}) == 4
    assert len({item.candidate_tree for item in (*sources, run)}) == 4
    current = entry.find_pilot_tester_run(task_id=_TASK_ID)
    assert current is not None and current.run == run and current.state == "failed"
    rows = [json.loads(line) for line in (tmp_path / "llm.jsonl").read_text("utf-8").splitlines()]
    assert {row["request_id"] for row in rows} == {_TASK_ID}
    assert [row["event"] for row in rows].count("pilot.repair.exhausted") == int(verified_failure)


@pytest.mark.parametrize("case", ["running", "no_receipt", "old_manifest", "passed"])
def test_pilot_does_not_review_failed_status_without_required_evidence(
    developer_project: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    run = _first_test(developer_project, register_checks=case != "old_manifest")
    if case == "old_manifest":
        _record_failed(run)
    if case == "no_receipt":
        entry.record_pilot_tester_stage(run=run, status="failed", execution_stopped=True)
    if case == "passed":
        _pass_test(run)
    invoke = Mock(return_value=_REPAIR)
    monkeypatch.setattr(entry, "_invoke_pilot", invoke)
    with pytest.raises((TaskConflictError, ValueError)):
        _review(run)
    invoke.assert_not_called()
    assert entry.find_pilot_repair_history(task_id=_TASK_ID) == ()


def test_pilot_timeout_keeps_reservation_and_refuses_replay(
    developer_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _first_test(developer_project)
    _record_failed(run)
    invoke = Mock(side_effect=TimeoutExpired("fixture", 1))
    monkeypatch.setattr(entry, "_invoke_pilot", invoke)
    with pytest.raises(TimeoutExpired):
        _review(run)
    with pytest.raises(TaskConflictError):
        _review(run)
    with pytest.raises(TaskConflictError):
        _claim_repair(run)
    invoke.assert_called_once()
    (pending,) = entry.find_pilot_repair_history(task_id=_TASK_ID)
    assert pending.state == "reserved" and pending.test_run == run


def test_pilot_reservation_blocks_concurrent_decisions_and_unchanged_retest(
    developer_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _first_test(developer_project)
    _record_failed(run)
    entered, finish = Event(), Event()

    def delayed_approval(*args: object, **kwargs: object) -> PilotDecision:
        entered.set()
        assert finish.wait(timeout=10)
        return _REPAIR

    invoke = Mock(side_effect=delayed_approval)
    monkeypatch.setattr(entry, "_invoke_pilot", invoke)
    with ThreadPoolExecutor(max_workers=1) as executor:
        review = executor.submit(_review, run)
        try:
            assert entered.wait(timeout=10)
            with pytest.raises(TaskConflictError):
                _review(run)
            (pending,) = entry.find_pilot_repair_history(task_id=_TASK_ID)
            assert pending.state == "reserved"
        finally:
            finish.set()
        assert review.result(timeout=10) == _REPAIR
    invoke.assert_called_once()
    fixed = _claim_repair(run)
    _publish_repair(developer_project, fixed, "candidate")
    with pytest.raises(ValueError, match="失败版本相同"):
        _claim_test(fixed)


def test_pilot_requires_original_owner_review_and_candidate(
    developer_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _first_test(developer_project)
    _record_failed(run)
    invoke = Mock(return_value=_REPAIR)
    monkeypatch.setattr(entry, "_invoke_pilot", invoke)
    with pytest.raises((ValueError, PermissionError)):
        _review(run, execution_stopped=False)
    with pytest.raises((ValueError, PermissionError)):
        _review(run, authorized=False)
    with monkeypatch.context() as foreign:
        foreign.setenv("CODEX_THREAD_ID", _OTHER)
        with pytest.raises(PermissionError):
            _review(run)
    invoke.assert_not_called()
    assert _review(run) == _REPAIR
    original = developer_project / _PATH
    original.write_text("changed outside reviewed candidate", encoding="utf-8")
    with pytest.raises((TaskConflictError, ValueError)):
        _claim_repair(run)
    original.write_text("candidate", encoding="utf-8")
    outside = developer_project / "unapproved.md"
    outside.write_text("unrelated change", encoding="utf-8")
    with pytest.raises((TaskConflictError, ValueError)):
        _claim_repair(run)
    outside.unlink()
    assert _claim_repair(run).task_id == _TASK_ID


@pytest.mark.parametrize("decision", [_STOP, _REPAIR.model_copy(update={"task_id": _OTHER})])
def test_pilot_stop_or_wrong_task_decision_cannot_start_repair(
    developer_project: Path, monkeypatch: pytest.MonkeyPatch, decision: PilotDecision
) -> None:
    run = _first_test(developer_project)
    _record_failed(run)
    invoke = Mock(return_value=decision)
    monkeypatch.setattr(entry, "_invoke_pilot", invoke)
    if decision == _STOP:
        assert _review(run) == _STOP
    else:
        with pytest.raises((TaskConflictError, ValueError)):
            _review(run)
    with pytest.raises(TaskConflictError):
        _claim_repair(run)
    with pytest.raises(TaskConflictError):
        _review(run)
    invoke.assert_called_once()
    current = entry.find_pilot_tester_run(task_id=_TASK_ID)
    assert current is not None and current.run == run and current.state == "failed"
