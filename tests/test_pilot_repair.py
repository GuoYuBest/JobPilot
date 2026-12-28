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
from workbench.workflow.pilot_review import (
    PilotAuditDefect,
    PilotReviewRun,
    claim_pilot_review,
    find_pilot_review,
    record_pilot_review_returned,
    record_pilot_review_started,
    require_pilot_workflow_review,
    verify_review_before_delivery,
)
from workbench.workflow.pilot_test_checks import PilotApprovedCheck, open_pilot_test_checks
from workbench.workflow.pilot_tester import PilotTesterRun
from workbench.workflow.task_store import TaskConflictError, lock_task_store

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


def _audit_report(run: PilotReviewRun, *, status: str, summary: str) -> str:
    return json.dumps({**run.model_dump(), "status": status, "summary": summary})


def test_audit_defect_repair_keeps_original_pass_and_requires_new_review(
    developer_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    test = _first_test(developer_project)
    _pass_test(test)
    original = PilotDeveloperRun(task_id=test.task_id, call_id=test.developer_call_id)
    require_pilot_workflow_review(original)
    with lock_task_store() as db, pytest.raises(TaskConflictError, match="只读审查"):
        verify_review_before_delivery(db, original)
    review, created = claim_pilot_review(test)
    assert created
    record_pilot_review_started(review.run)
    issued_summary = "输入边界为空时提前退出，遗漏结果持久化"
    old_review = record_pilot_review_returned(
        review.run,
        _audit_report(review.run, status="defects", summary=f"{_PATH} | {issued_summary}"),
    )
    assert old_review.defect == PilotAuditDefect(path=_PATH, summary=issued_summary)
    with pytest.raises(TaskConflictError):
        _review(test)
    invoke = Mock(return_value=_REPAIR)
    monkeypatch.setattr(entry, "_invoke_pilot", invoke)
    with pytest.raises(TaskConflictError):
        entry.review_pilot_audit_defect(
            test_run=test,
            review_run=review.run.model_copy(update={"call_id": "4" * 32}),
            authorized=True,
            execution_stopped=True,
        )
    invoke.assert_not_called()
    assert (
        entry.review_pilot_audit_defect(
            test_run=test,
            review_run=review.run,
            authorized=True,
            execution_stopped=True,
        )
        == _REPAIR
    )
    invoke.assert_called_once()
    evidence = invoke.call_args.kwargs["repair"]
    assert evidence.audit_run == review.run
    assert evidence.failed_check_ids == ()
    assert evidence.diagnosis == f"{_PATH} | {issued_summary}"
    original_test = entry.find_pilot_tester_run(task_id=test.task_id)
    assert original_test is not None and original_test.state == "passed"
    with pytest.raises(TaskConflictError):
        entry.review_pilot_audit_defect(
            test_run=test,
            review_run=review.run,
            authorized=True,
            execution_stopped=True,
        )
    invoke.assert_called_once()

    fixed = entry.claim_pilot_repair(test_run=test, authorized=True, role_available=True)
    _publish_repair(developer_project, fixed, "new independently verifiable revision")
    retest = _claim_test(fixed)
    assert retest.task_id == test.task_id
    assert retest.check_ids == test.check_ids
    assert retest.candidate_tree != test.candidate_tree
    _register_checks(developer_project, retest)
    entry.record_pilot_tester_stage(run=retest, status="started")
    _pass_test(retest)
    with lock_task_store() as db, pytest.raises(TaskConflictError, match="只读审查"):
        verify_review_before_delivery(db, fixed)
    fresh, created = claim_pilot_review(retest)
    assert created and fresh.run != old_review.run
    record_pilot_review_started(fresh.run)
    passed = record_pilot_review_returned(
        fresh.run,
        _audit_report(fresh.run, status="passed", summary="修订版本审查通过"),
    )
    with lock_task_store() as db:
        verify_review_before_delivery(db, fixed)
    assert find_pilot_review(test.task_id) == passed
    assert find_pilot_review(test.task_id, call_id=old_review.run.call_id) == old_review
    (archived,) = entry.find_pilot_repair_history(task_id=test.task_id)
    assert archived.audit_call_id == old_review.run.call_id
    assert archived.test_run == test
    assert len(archived.results) == len(test.check_ids)
    assert all(item.outcome == "passed" for item in archived.results)
    assert issued_summary not in (tmp_path / "llm.jsonl").read_text("utf-8")


@pytest.mark.parametrize(
    "summary",
    [
        "既有自由文本未定位到候选文件",
        f"{_OTHER} | 路径超出已审查变更",
        f"{_PATH} |   ",
        f"{_PATH} | 缺少边界检查 | 多个字段",
        f"{_PATH} | 有疑似凭证：api_key=fake_dummy_only",
    ],
)
def test_unverified_audit_defect_keeps_status_and_never_opens_repair(
    developer_project: Path, monkeypatch: pytest.MonkeyPatch, summary: str
) -> None:
    test = _first_test(developer_project)
    _pass_test(test)
    review, _ = claim_pilot_review(test)
    record_pilot_review_started(review.run)
    result = record_pilot_review_returned(
        review.run,
        _audit_report(review.run, status="defects", summary=summary),
    )
    assert result.state == "defects" and result.defect is None
    invoke = Mock(return_value=_REPAIR)
    monkeypatch.setattr(entry, "_invoke_pilot", invoke)
    with pytest.raises(TaskConflictError):
        entry.review_pilot_audit_defect(
            test_run=test,
            review_run=review.run,
            authorized=True,
            execution_stopped=True,
        )
    invoke.assert_not_called()
    assert not entry.find_pilot_repair_history(task_id=test.task_id)


def test_legacy_review_remains_queryable_after_history_is_initialized(
    developer_project: Path,
) -> None:
    test = _first_test(developer_project)
    _pass_test(test)
    call_id = "4" * 32
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE pilot_audit_runs (
            task_id TEXT PRIMARY KEY NOT NULL REFERENCES pilot_developer_runs(task_id),
            developer_call_id TEXT NOT NULL,
            test_call_id TEXT NOT NULL UNIQUE,
            call_id TEXT NOT NULL UNIQUE,
            candidate_tree TEXT NOT NULL,
            state TEXT NOT NULL
        ) STRICT""")
        db.execute(
            "INSERT INTO pilot_audit_runs VALUES (?, ?, ?, ?, ?, 'started')",
            (test.task_id, test.developer_call_id, test.call_id, call_id, test.candidate_tree),
        )
    legacy = find_pilot_review(test.task_id)
    assert legacy is not None and legacy.state == "started" and legacy.defect is None
    assert legacy.run.call_id == call_id

    receipt = _audit_report(legacy.run, status="defects", summary="旧版缺陷无定位证据")
    reviewed = record_pilot_review_returned(legacy.run, receipt)
    assert reviewed.state == "defects" and reviewed.defect is None
    assert claim_pilot_review(test) == (reviewed, False)
    assert find_pilot_review(test.task_id, call_id=call_id) == reviewed


def test_audit_and_test_failures_share_one_repair_limit(
    developer_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    invoke = Mock(return_value=_REPAIR)
    monkeypatch.setattr(entry, "_invoke_pilot", invoke)
    test = _first_test(developer_project)
    for round_number in range(4):
        if round_number == 1:
            _record_failed(test)
            assert _review(test) == _REPAIR
        else:
            _pass_test(test)
            review, _ = claim_pilot_review(test)
            record_pilot_review_started(review.run)
            receipt = _audit_report(
                review.run,
                status="defects",
                summary=f"{_PATH} | 仍可复现的边界错误",
            )
            record_pilot_review_returned(review.run, receipt)
            exhausted = round_number == 3
            with pytest.raises(PilotRepairLimitError) if exhausted else nullcontext():
                assert (
                    entry.review_pilot_audit_defect(
                        test_run=test,
                        review_run=review.run,
                        authorized=True,
                        execution_stopped=True,
                    )
                    == _REPAIR
                )
            if exhausted:
                with pytest.raises(TaskConflictError):
                    record_pilot_review_returned(review.run, receipt)
                break
        fixed = _claim_repair(test)
        _publish_repair(developer_project, fixed, f"repair round {round_number + 1}")
        test = _claim_test(fixed)
        _register_checks(developer_project, test)
        entry.record_pilot_tester_stage(run=test, status="started")
    assert invoke.call_count == 3
    history = entry.find_pilot_repair_history(task_id=test.task_id)
    assert [record.round_number for record in history] == [1, 2, 3]
    assert [record.audit_call_id is not None for record in history] == [True, False, True]
    raw_events = (tmp_path / "llm.jsonl").read_text("utf-8")
    assert [json.loads(line)["event"] for line in raw_events.splitlines()].count(
        "pilot.repair.exhausted"
    ) == 1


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
