"""桌面宿主自动推进原任务的独测、总控复核和有界返修。"""

import json
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from pathlib import Path
from subprocess import TimeoutExpired
from unittest.mock import Mock

import pytest
from test_pilot_developer import _CHECKS, _OTHER, _PATH, _TASK_ID, _ready_test_worktree, _receipt
from test_pilot_developer import developer_project as developer_project
from test_pilot_repair import (
    _APPROVED_CHECKS,
    _REPAIR,
    _STOP,
    _claim_repair,
    _first_test,
    _record_failed,
    _review,
)

from backend.config import get_development_settings
from workbench.agents.pilot_tester import PilotTestResult
from workbench.tools.tool_scope import ToolError
from workbench.workflow import entry, pilot_developer, pilot_quality, pilot_tester
from workbench.workflow import pilot_test_checks as mailbox
from workbench.workflow.intent.task_state import UnconfirmedResultError
from workbench.workflow.pilot_developer import PilotDeveloperRun
from workbench.workflow.pilot_quality import (
    PilotDefect,
    PilotQualityResult,
    _repair_candidate,
    run_pilot_quality_loop,
)
from workbench.workflow.pilot_tester import PilotTesterRun, PilotTesterSnapshot, PilotTestRetry
from workbench.workflow.task_store import TaskConflictError, lock_task_store

_DEFECT = PilotDefect(
    check_id=_CHECKS[0],
    path=_PATH,
    summary="验收断言要求的结果与实际输出不符",
)


@pytest.fixture
def ready(developer_project: Path) -> PilotDeveloperRun:
    (developer_project / ".git/info/exclude").write_text("/output/temp/*\n", encoding="utf-8")
    return _ready_test_worktree(developer_project)


def _test_executor(
    capsys: pytest.CaptureFixture[str],
    *,
    reported_call: str | None = None,
) -> Mock:
    def run(
        attempt: PilotTesterRun,
        session: str,
        started: Callable[[], None],
    ) -> str:
        started()
        results = []
        for check_id in attempt.check_ids:
            capsys.readouterr()
            assert mailbox.main((session, check_id)) == 0
            results.append({"check_id": check_id, "outcome": capsys.readouterr().out.strip()})
        outcomes = [result["outcome"] for result in results]
        status = (
            "failed"
            if "failed" in outcomes
            else "blocked"
            if "unverified" in outcomes
            else "passed"
        )
        return json.dumps(
            {
                "task_id": attempt.task_id,
                "developer_call_id": attempt.developer_call_id,
                "call_id": reported_call or attempt.call_id,
                "candidate_tree": attempt.candidate_tree,
                "status": status,
                "results": results,
            }
        )

    return Mock(side_effect=run)


def _repair_executor(root: Path) -> Mock:
    def run(attempt: PilotDeveloperRun, defect: PilotDefect, started: Callable[[], None]) -> str:
        assert defect == _DEFECT
        started()
        candidate = root / _PATH
        candidate.write_text(candidate.read_text(encoding="utf-8") + "\nrepair", encoding="utf-8")
        return _receipt(attempt)

    return Mock(side_effect=run)


def _mock_outcomes(monkeypatch: pytest.MonkeyPatch, execute: Mock) -> None:
    def checked(root: Path, check: mailbox.PilotApprovedCheck) -> PilotTestResult:
        outcome = execute(root, check)
        return PilotTestResult(check_id=check.check_id, outcome=outcome)

    monkeypatch.setattr(mailbox, "_execute_check", checked)


def _run_quality(
    ready: PilotDeveloperRun,
    *,
    tester: Mock,
    repair: Mock,
    diagnosis: Mock,
    checks: tuple[mailbox.PilotApprovedCheck, ...] = _APPROVED_CHECKS,
    test_retry: PilotTestRetry | None = None,
) -> PilotQualityResult:
    return run_pilot_quality_loop(
        developer_run=ready,
        checks=checks,
        authorized=True,
        tester_available=True,
        developer_available=True,
        run_tester=tester,
        run_repair=repair,
        diagnose_failure=diagnosis,
        test_retry=test_retry,
    )


def test_external_repair_rechecks_write_access_before_dispatch(
    developer_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tested = _first_test(developer_project)
    _record_failed(tested)
    monkeypatch.setattr(entry, "_invoke_pilot", Mock(return_value=_REPAIR))
    entry.review_pilot_test_failure(
        test_run=tested, diagnosis=_DEFECT.summary, authorized=True, execution_stopped=True
    )
    repair = _claim_repair(tested)
    settings = get_development_settings().model_copy(update={"allow_writes": False})
    monkeypatch.setattr(pilot_developer, "get_development_settings", lambda: settings)
    dispatch = Mock()

    with pytest.raises(PermissionError, match="写入权限未启用"):
        _repair_candidate(repair, _DEFECT, dispatch)

    dispatch.assert_not_called()
    assert entry.find_pilot_developer_run(task_id=repair.task_id) == repair
    assert entry.find_pilot_repair_history(task_id=repair.task_id)[-1].state == "claimed"


def test_retry_without_original_call_does_not_bind_preflight(
    ready: PilotDeveloperRun, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    initial = entry.read_pilot_state(ready)
    tester, repair, diagnosis = _test_executor(capsys), Mock(), Mock()
    with pytest.raises(TaskConflictError, match="原独测受阻调用"):
        run_pilot_quality_loop(
            developer_run=ready,
            checks=_APPROVED_CHECKS[:1],
            authorized=True,
            tester_available=True,
            developer_available=True,
            run_tester=tester,
            run_repair=repair,
            diagnose_failure=diagnosis,
            test_retry=PilotTestRetry(
                blocked_call_id=ready.call_id, execution_stopped=True, recovery_verified=True
            ),
        )
    tester.assert_not_called()
    assert entry.read_pilot_state(ready) == initial
    _mock_outcomes(monkeypatch, Mock(return_value="passed"))
    corrected = _run_quality(ready, tester=tester, repair=repair, diagnosis=diagnosis)
    assert corrected.status == "passed_waiting_review"
    tester.assert_called_once()


def test_probe_cannot_bind_a_changed_candidate(
    ready: PilotDeveloperRun, developer_project: Path
) -> None:
    initial = entry.read_pilot_state(ready)
    candidate = developer_project / _PATH
    original = candidate.read_bytes()
    tester = Mock()

    def probe() -> bool:
        candidate.write_bytes(original + b"\ndrift")
        return True

    with pytest.raises(TaskConflictError, match="前置检查期间变化"):
        run_pilot_quality_loop(
            developer_run=ready,
            checks=_APPROVED_CHECKS,
            authorized=True,
            tester_available=True,
            developer_available=True,
            run_tester=tester,
            run_repair=Mock(),
            diagnose_failure=Mock(),
            preflight_tester=probe,
        )
    tester.assert_not_called()
    candidate.write_bytes(original)
    assert entry.read_pilot_state(ready) == initial


def test_technical_retry_runs_only_blocked_check_on_same_candidate(
    ready: PilotDeveloperRun, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    checked: list[str] = []

    def execute(_root: Path, check: mailbox.PilotApprovedCheck) -> PilotTestResult:
        checked.append(check.check_id)
        if check.check_id == _CHECKS[1] and len(checked) == 2:
            return PilotTestResult(
                check_id=check.check_id, outcome="unverified", reason="tool_unavailable"
            )
        return PilotTestResult(check_id=check.check_id, outcome="passed")

    monkeypatch.setattr(mailbox, "_execute_check", execute)
    tester = _test_executor(capsys)
    repair = Mock()
    diagnosis = Mock()
    blocked = _run_quality(ready, tester=tester, repair=repair, diagnosis=diagnosis)
    assert blocked.status == "blocked" and blocked.test_run is not None

    retry = PilotTestRetry(
        blocked_call_id=blocked.test_run.call_id, execution_stopped=True, recovery_verified=True
    )
    resumed = _run_quality(
        ready, tester=tester, repair=repair, diagnosis=diagnosis, test_retry=retry
    )
    assert resumed.status == "passed_waiting_review" and resumed.test_run is not None
    assert resumed.test_run.candidate_tree == blocked.test_run.candidate_tree
    assert resumed.test_run.call_id != blocked.test_run.call_id
    assert checked == [*_CHECKS, _CHECKS[1]]
    assert tester.call_count == 2
    repair.assert_not_called()
    diagnosis.assert_not_called()


def test_native_failed_report_with_timeout_blocks_repair_and_binds_signed_checks(
    ready: PilotDeveloperRun, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    failed = mailbox.PilotApprovedCheck(
        _DEFECT.check_id, "pytest", ("tests/test_case.py::test_failure",), timeout_seconds=60
    )
    slow = mailbox.PilotApprovedCheck(
        "slow", "pytest", ("tests/test_case.py::test_slow",), timeout_seconds=90
    )
    check = Mock(side_effect=[ToolError("check_failed", "1 failed", 1), ToolError("timeout")])
    monkeypatch.setitem(mailbox._PYTHON, "pytest", check)
    record = Mock(wraps=entry.record_pilot_tester_stage)
    monkeypatch.setattr(entry, "record_pilot_tester_stage", record)
    pilot = Mock(return_value=_REPAIR)
    monkeypatch.setattr(entry, "_invoke_pilot", pilot)
    tester, repair, diagnosis = _test_executor(capsys), Mock(), Mock(return_value=_DEFECT)
    run = partial(_run_quality, ready, tester=tester, repair=repair, diagnosis=diagnosis)

    blocked = run(checks=(failed, slow))
    assert record.call_args.kwargs["status"] == "failed"
    assert blocked.status == "blocked" and blocked.test_run is not None
    saved = entry.read_pilot_state(ready)
    assert saved.test and saved.test.state == "blocked" and saved.test.run == blocked.test_run
    expected = (
        PilotTestResult(check_id=failed.check_id, outcome="failed", timeout_seconds=60),
        PilotTestResult(
            check_id=slow.check_id, outcome="unverified", reason="timeout", timeout_seconds=90
        ),
    )
    assert saved.test.results == blocked.test_results == expected
    assert saved.reason == "mixed.timeout" and saved.recovery == "manual_check"
    with pytest.raises(TaskConflictError):
        _review(blocked.test_run)
    longer = replace(slow, timeout_seconds=180)
    for changed in (replace(slow, targets=("tests/test_case.py::test_other",)), longer):
        with pytest.raises(TaskConflictError):
            run(checks=(failed, changed))
    retry = PilotTestRetry(
        blocked_call_id=blocked.test_run.call_id, execution_stopped=True, recovery_verified=True
    )
    with pytest.raises(TaskConflictError, match="已确认失败"):
        run(checks=(failed, longer), test_retry=retry)
    assert run(checks=(failed, slow)) == blocked
    assert entry.read_pilot_state(ready) == saved
    assert entry.find_pilot_repair_history(task_id=ready.task_id) == ()
    assert check.call_count == 2
    tester.assert_called_once()
    diagnosis.assert_not_called()
    pilot.assert_not_called()
    repair.assert_not_called()


@pytest.mark.parametrize("passes", [True, False])
def test_approved_acceptance_runs_before_formal_claim(
    ready: PilotDeveloperRun,
    passes: bool,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    early = mailbox.PilotApprovedCheck(
        _CHECKS[0], "pytest", ("tests/test_case.py::test_acceptance",), before_tester_claim=True
    )
    outcome = PilotTestResult(
        check_id=early.check_id,
        outcome="passed" if passes else "failed",
        timeout_seconds=mailbox._effective_timeout(early),
    )

    def preflight(_root: Path, check: mailbox.PilotApprovedCheck) -> PilotTestResult:
        assert check == early and entry.find_pilot_tester_run(task_id=ready.task_id) is None
        return outcome

    monkeypatch.setattr(pilot_quality, "_execute_check", preflight)
    formal = Mock(
        side_effect=lambda _root, check: PilotTestResult(
            check_id=check.check_id,
            outcome="passed",
            timeout_seconds=mailbox._effective_timeout(check),
        )
    )
    monkeypatch.setattr(mailbox, "_execute_check", formal)
    tester = _test_executor(capsys)

    def run(checks: tuple[mailbox.PilotApprovedCheck, ...]) -> PilotQualityResult:
        return run_pilot_quality_loop(
            developer_run=ready,
            authorized=True,
            tester_available=True,
            developer_available=True,
            run_tester=tester,
            run_repair=Mock(),
            diagnose_failure=Mock(),
            checks=checks,
        )

    with pytest.raises(ValueError, match="单个 pytest 用例"):
        run((replace(early, targets=("tests/test_case.py",)),))
    result = run((early, _APPROVED_CHECKS[1]))
    if passes:
        assert result.status == "passed_waiting_review"
        assert formal.call_count == 2
        tester.assert_called_once()
    else:
        assert result.status == "preflight_blocked" and result.test_results == (outcome,)
        assert entry.find_pilot_tester_run(task_id=ready.task_id) is None
        tester.assert_not_called()
        formal.assert_not_called()


def test_early_checks_cannot_expand_an_existing_formal_check_plan(
    ready: PilotDeveloperRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    with lock_task_store() as db, db:
        db.execute("CREATE TABLE pilot_test_check_manifests (task_id TEXT, digest BLOB) STRICT")
        db.execute(
            "INSERT INTO pilot_test_check_manifests VALUES (?, ?)",
            (ready.task_id, mailbox._check_manifest(_APPROVED_CHECKS)),
        )
    execute = Mock()
    launch = Mock()
    monkeypatch.setattr(pilot_quality, "_execute_check", execute)
    substitute = mailbox.PilotApprovedCheck(
        _CHECKS[0], "pytest", ("tests/test_case.py::test_acceptance",), before_tester_claim=True
    )
    with pytest.raises(TaskConflictError, match="固定检查清单"):
        run_pilot_quality_loop(
            developer_run=ready,
            authorized=True,
            tester_available=True,
            developer_available=True,
            run_tester=launch,
            run_repair=Mock(),
            diagnose_failure=Mock(),
            checks=(substitute, _APPROVED_CHECKS[1]),
        )
    execute.assert_not_called()
    launch.assert_not_called()


def test_early_checks_require_development_to_remain_enabled(
    ready: PilotDeveloperRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_development_settings().model_copy(update={"enabled": False})
    monkeypatch.setattr(pilot_tester, "get_development_settings", lambda: settings)
    execute = Mock()
    tester = Mock()
    monkeypatch.setattr(pilot_quality, "_execute_check", execute)
    early = mailbox.PilotApprovedCheck(
        _CHECKS[0], "pytest", ("tests/test_case.py::test_acceptance",), before_tester_claim=True
    )
    with pytest.raises(PermissionError, match="工作台开发调用未启用"):
        run_pilot_quality_loop(
            developer_run=ready,
            authorized=True,
            tester_available=True,
            developer_available=True,
            run_tester=tester,
            run_repair=Mock(),
            diagnose_failure=Mock(),
            checks=(early, _APPROVED_CHECKS[1]),
        )
    execute.assert_not_called()
    tester.assert_not_called()
    assert entry.find_pilot_tester_run(task_id=ready.task_id) is None


def test_verified_failure_runs_same_task_repair_and_stops_at_readonly_review(
    developer_project: Path,
    ready: PilotDeveloperRun,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    checks = Mock(side_effect=("failed", "passed", "passed", "passed"))
    _mock_outcomes(monkeypatch, checks)
    pilot = Mock(return_value=_REPAIR)
    monkeypatch.setattr(entry, "_invoke_pilot", pilot)
    tester = _test_executor(capsys)
    repair = _repair_executor(developer_project)
    diagnosis = Mock(return_value=_DEFECT)

    result = _run_quality(ready, tester=tester, repair=repair, diagnosis=diagnosis)

    assert result.status == "passed_waiting_review"
    assert result.developer_run != ready
    current = entry.find_pilot_tester_run(task_id=_TASK_ID)
    assert current is not None and current.state == "passed"
    assert current.run == result.test_run
    assert current.run.developer_call_id == result.developer_run.call_id
    failed, verified = [call.args[0] for call in tester.call_args_list]
    assert failed.task_id == verified.task_id == result.developer_run.task_id == _TASK_ID
    assert failed.call_id != verified.call_id and failed.candidate_tree != verified.candidate_tree
    repair.assert_called_once()
    diagnosis.assert_called_once()
    suspected: PilotTesterSnapshot = diagnosis.call_args.args[0]
    assert suspected.run == failed and suspected.state == "failed"
    pilot.assert_called_once()
    assert (
        pilot.call_args.kwargs["task_id"]
        == pilot.call_args.kwargs["planning_request_id"]
        == _TASK_ID
    )
    assert [call.args[1] for call in checks.call_args_list] == list(_APPROVED_CHECKS) * 2
    (archived,) = entry.find_pilot_repair_history(task_id=_TASK_ID)
    assert archived.test_run == failed and archived.repair_call_id == result.developer_run.call_id

    rows = [json.loads(line) for line in (tmp_path / "llm.jsonl").read_text("utf-8").splitlines()]
    assert {row["request_id"] for row in rows} == {_TASK_ID}
    assert not {"request.started", "pilot.developer.completed"} & {row["event"] for row in rows}


def test_three_verified_repairs_exhaust_budget_without_a_fourth_pilot_call(
    developer_project: Path,
    ready: PilotDeveloperRun,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _mock_outcomes(monkeypatch, Mock(side_effect=("failed", "passed") * 4))
    pilot = Mock(return_value=_REPAIR)
    monkeypatch.setattr(entry, "_invoke_pilot", pilot)
    tester = _test_executor(capsys)
    repair = _repair_executor(developer_project)
    diagnosis = Mock(return_value=_DEFECT)

    result = _run_quality(ready, tester=tester, repair=repair, diagnosis=diagnosis)

    assert result.status == "exhausted"
    assert tester.call_count == 4
    assert repair.call_count == pilot.call_count == 3
    attempts = [call.args[0] for call in tester.call_args_list]
    assert {attempt.task_id for attempt in attempts} == {_TASK_ID}
    assert (
        len({attempt.call_id for attempt in attempts})
        == len({a.candidate_tree for a in attempts})
        == 4
    )
    assert [
        record.test_run for record in entry.find_pilot_repair_history(task_id=_TASK_ID)
    ] == attempts[:3]


@pytest.mark.parametrize(
    ("outcomes", "defect", "expected"),
    [
        (("unverified", "passed"), _DEFECT, "blocked"),
        (("failed", "passed"), None, "needs_diagnosis"),
    ],
)
def test_insufficient_or_unauthorized_defect_evidence_cannot_reach_pilot(
    ready: PilotDeveloperRun,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    outcomes: tuple[str, ...],
    defect: PilotDefect | None,
    expected: str,
) -> None:
    _mock_outcomes(monkeypatch, Mock(side_effect=outcomes))
    pilot, repair = Mock(), Mock()
    monkeypatch.setattr(entry, "_invoke_pilot", pilot)

    result = _run_quality(
        ready, tester=_test_executor(capsys), repair=repair, diagnosis=Mock(return_value=defect)
    )

    assert result.status == expected
    pilot.assert_not_called()
    repair.assert_not_called()
    assert entry.find_pilot_repair_history(task_id=_TASK_ID) == ()


@pytest.mark.parametrize(
    ("defect", "error"),
    [
        (PilotDefect(_CHECKS[1], _PATH, _DEFECT.summary), ValueError),
        (PilotDefect(_CHECKS[0], "outside.md", _DEFECT.summary), PermissionError),
    ],
)
def test_diagnosis_must_match_a_real_failed_check_and_an_authorized_path(
    ready: PilotDeveloperRun,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    defect: PilotDefect,
    error: type[Exception],
) -> None:
    _mock_outcomes(monkeypatch, Mock(side_effect=("failed", "passed")))
    pilot, repair = Mock(), Mock()
    monkeypatch.setattr(entry, "_invoke_pilot", pilot)

    with pytest.raises(error):
        _run_quality(
            ready, tester=_test_executor(capsys), repair=repair, diagnosis=Mock(return_value=defect)
        )

    pilot.assert_not_called()
    repair.assert_not_called()


def test_pilot_stop_preserves_failed_receipt_without_launching_developer(
    ready: PilotDeveloperRun,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _mock_outcomes(monkeypatch, Mock(side_effect=("failed", "passed")))
    pilot = Mock(return_value=_STOP)
    monkeypatch.setattr(entry, "_invoke_pilot", pilot)
    repair = Mock()
    tester = _test_executor(capsys)

    result = _run_quality(ready, tester=tester, repair=repair, diagnosis=Mock(return_value=_DEFECT))

    assert result.status == "stopped"
    pilot.assert_called_once()
    tester.assert_called_once()
    repair.assert_not_called()
    (record,) = entry.find_pilot_repair_history(task_id=_TASK_ID)
    assert record.state == "stopped" and record.test_run == result.test_run


@pytest.mark.parametrize(
    "error",
    [UnconfirmedResultError("模拟响应中断"), TimeoutExpired("fixture", 1)],
)
def test_unknown_pilot_outcome_keeps_reservation_and_refuses_to_dispatch_again(
    ready: PilotDeveloperRun,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
) -> None:
    _mock_outcomes(monkeypatch, Mock(side_effect=("failed", "passed")))
    pilot = Mock(side_effect=error)
    monkeypatch.setattr(entry, "_invoke_pilot", pilot)
    tester, repair = _test_executor(capsys), Mock()
    diagnosis = Mock(return_value=_DEFECT)

    first = _run_quality(ready, tester=tester, repair=repair, diagnosis=diagnosis)
    repeated = _run_quality(ready, tester=tester, repair=repair, diagnosis=diagnosis)

    assert first.status == repeated.status == "unknown"
    assert first.test_run == repeated.test_run
    tester.assert_called_once()
    pilot.assert_called_once()
    repair.assert_not_called()
    assert [item.state for item in entry.find_pilot_repair_history(task_id=_TASK_ID)] == [
        "reserved"
    ]


def test_worktree_change_after_test_disallows_automatic_repair(
    developer_project: Path,
    ready: PilotDeveloperRun,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _mock_outcomes(monkeypatch, Mock(side_effect=("failed", "passed")))
    pilot, repair = Mock(), Mock()
    monkeypatch.setattr(entry, "_invoke_pilot", pilot)

    def diagnose(snapshot: PilotTesterSnapshot) -> PilotDefect:
        assert snapshot.state == "failed"
        (developer_project / _PATH).write_text("changed after failed candidate", encoding="utf-8")
        return _DEFECT

    with pytest.raises(TaskConflictError, match="候选"):
        _run_quality(
            ready,
            tester=_test_executor(capsys),
            repair=repair,
            diagnosis=Mock(side_effect=diagnose),
        )

    pilot.assert_not_called()
    repair.assert_not_called()


def test_wrong_native_report_cannot_prompt_pilot_or_relaunch_active_tester(
    ready: PilotDeveloperRun,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _mock_outcomes(monkeypatch, Mock(side_effect=("failed", "passed")))
    pilot, repair, diagnosis = Mock(), Mock(), Mock()
    monkeypatch.setattr(entry, "_invoke_pilot", pilot)
    tester = _test_executor(capsys, reported_call=_OTHER)

    with pytest.raises(ValueError, match="编号"):
        _run_quality(ready, tester=tester, repair=repair, diagnosis=diagnosis)
    repeated = _run_quality(ready, tester=tester, repair=repair, diagnosis=diagnosis)

    assert repeated.status == "unknown"
    current = entry.find_pilot_tester_run(task_id=_TASK_ID)
    assert current is not None and current.state == "started"
    tester.assert_called_once()
    pilot.assert_not_called()
    repair.assert_not_called()
    diagnosis.assert_not_called()


@pytest.mark.parametrize("oversized", [False, True])
def test_invalid_check_plan_leaves_initial_tester_unclaimed(
    ready: PilotDeveloperRun,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    oversized: bool,
) -> None:
    tester, repair, diagnosis = Mock(), Mock(), Mock()
    checks = (
        tuple(mailbox.PilotApprovedCheck(f"f{i}", "frontend_tests") for i in range(33))
        if oversized
        else (mailbox.PilotApprovedCheck("bad", "frontend_tests", ("unapproved.ts",)),)
    )
    initial = entry.read_pilot_state(ready)
    with pytest.raises(ValueError, match="32" if oversized else "目标"):
        run_pilot_quality_loop(
            developer_run=ready,
            checks=checks,
            authorized=True,
            tester_available=True,
            developer_available=True,
            run_tester=tester,
            run_repair=repair,
            diagnose_failure=diagnosis,
        )
    assert entry.find_pilot_tester_run(task_id=ready.task_id) is None
    tester.assert_not_called()
    repair.assert_not_called()
    diagnosis.assert_not_called()
    assert entry.read_pilot_state(ready) == initial
    _mock_outcomes(monkeypatch, Mock(return_value="passed"))
    corrected = _run_quality(
        ready, tester=_test_executor(capsys), repair=repair, diagnosis=diagnosis
    )
    assert corrected.status == "passed_waiting_review"
