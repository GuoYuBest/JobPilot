"""隔离任务库验证技术续测只替换当前独测指针并保留原证据。"""

from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from typing import Literal

import pytest
from test_pilot_developer import _OTHER, _PATH, _ready_test_worktree, _test_report
from test_pilot_developer import developer_project as developer_project

from workbench.agents.pilot_tester import PilotTestResult
from workbench.workflow.pilot_developer import PilotDeveloperRun
from workbench.workflow.pilot_test_checks import PilotApprovedCheck, open_pilot_test_checks
from workbench.workflow.pilot_tester import (
    PilotTesterRun,
    PilotTestRetry,
    claim_pilot_test_retry,
    claim_pilot_tester,
    find_pilot_tester_run,
    read_pilot_test_retry,
    record_pilot_tester_stage,
)
from workbench.workflow.task_store import TaskConflictError

_TARGET = "tests/test_example.py"
_CHECKS = tuple(
    PilotApprovedCheck(f"case{i}", "pytest", (f"{_TARGET}::test_case{i}",)) for i in range(5)
)
_RETRY_CHECKS = (
    *_CHECKS[:4],
    PilotApprovedCheck("case4", "pytest", (f"{_TARGET}::test_case4",), timeout_seconds=180),
)
_PASSED = tuple(
    PilotTestResult(check_id=check.check_id, outcome="passed", timeout_seconds=90)
    for check in _CHECKS[:4]
)
_TIMEOUT = PilotTestResult(
    check_id="case4", outcome="unverified", reason="timeout", timeout_seconds=90
)


def _record(
    run: PilotTesterRun,
    results: tuple[PilotTestResult, ...],
    status: Literal["blocked", "passed"] = "blocked",
) -> None:
    record_pilot_tester_stage(
        run=run,
        status=status,
        report=_test_report(
            run,
            status=status,
            results=[item.model_dump(include={"check_id", "outcome"}) for item in results],
        ),
        execution_stopped=True,
        report_origin_verified=True,
        verified_results=results,
    )


def _blocked_run(
    project: Path, results: tuple[PilotTestResult, ...] = (*_PASSED, _TIMEOUT)
) -> tuple[PilotDeveloperRun, PilotTesterRun]:
    (project / ".git/info/exclude").write_text("/output/temp/*\n", encoding="utf-8")
    developer = _ready_test_worktree(project)
    run = claim_pilot_tester(
        developer_run=developer,
        check_ids=tuple(check.check_id for check in _CHECKS),
        authorized=True,
        role_available=True,
    )
    with open_pilot_test_checks(run, _CHECKS):
        record_pilot_tester_stage(run=run, status="started")
    _record(run, results)
    return developer, run


def _retry(
    developer: PilotDeveloperRun,
    original: PilotTesterRun,
    checks: Sequence[PilotApprovedCheck] = _RETRY_CHECKS,
) -> PilotTesterRun:
    return claim_pilot_test_retry(
        developer_run=developer,
        checks=checks,
        retry=PilotTestRetry(
            blocked_call_id=original.call_id, execution_stopped=True, recovery_verified=True
        ),
        authorized=True,
        role_available=True,
    )


def test_retry_preserves_blocked_evidence_and_replaces_only_active_pointer(
    developer_project: Path,
) -> None:
    developer, original = _blocked_run(developer_project)
    run = _retry(developer, original)

    assert run == original.model_copy(update={"call_id": run.call_id})
    assert run.call_id != original.call_id
    archived = read_pilot_test_retry(run)
    assert archived is not None
    previous, digest = archived
    assert previous.run == original and previous.state == "blocked"
    assert previous.results == (*_PASSED, _TIMEOUT) and len(digest) == 32
    active = find_pilot_tester_run(task_id=run.task_id)
    assert active is not None and active.run == run and active.state == "claimed"
    with pytest.raises(TaskConflictError, match="调用或阶段"):
        record_pilot_tester_stage(run=original, status="started")

    record_pilot_tester_stage(run=run, status="started")
    restarted = (*_PASSED, PilotTestResult(check_id="case4", outcome="passed", timeout_seconds=180))
    forged = (_PASSED[0].model_copy(update={"timeout_seconds": 100}), *restarted[1:])
    with pytest.raises(ValueError, match="原已通过的逐项证据"):
        _record(run, forged, "passed")
    _record(run, restarted, "passed")
    signed = find_pilot_tester_run(task_id=run.task_id)
    assert signed is not None and signed.state == "passed" and signed.results == restarted
    assert read_pilot_test_retry(run) == archived


@pytest.mark.parametrize(
    "results",
    [
        (*_PASSED, PilotTestResult(check_id="case4", outcome="unverified")),
        (*_PASSED, PilotTestResult(check_id="case4", outcome="failed")),
        (*_PASSED[:2], _TIMEOUT),
    ],
)
def test_missing_or_nonrecoverable_evidence_preserves_original_run(
    developer_project: Path, results: tuple[PilotTestResult, ...]
) -> None:
    developer, original = _blocked_run(developer_project, results)
    with pytest.raises(TaskConflictError, match="技术诊断|已确认失败|缺少完整逐项证据"):
        _retry(developer, original)
    active = find_pilot_tester_run(task_id=original.task_id)
    assert active is not None and active.run == original and active.results == results


def test_retry_rejects_candidate_drift_and_wrong_owner(
    developer_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    developer, original = _blocked_run(developer_project)
    with monkeypatch.context() as context:
        context.setenv("CODEX_THREAD_ID", _OTHER)
        with pytest.raises(PermissionError, match="原开发任务归属"):
            _retry(developer, original)
    (developer_project / _PATH).write_text("drifted", encoding="utf-8")
    with pytest.raises(TaskConflictError, match="原独测候选内容已变化"):
        _retry(developer, original)
    active = find_pilot_tester_run(task_id=original.task_id)
    assert active is not None and active.run == original and active.state == "blocked"


def test_retry_rejects_changed_scope_and_unchanged_timeout(developer_project: Path) -> None:
    developer, original = _blocked_run(developer_project)
    wrong_scope = (
        *_RETRY_CHECKS[:4],
        PilotApprovedCheck("case4", "pytest", (f"{_TARGET}::test_other",), timeout_seconds=180),
    )
    with pytest.raises((ValueError, TaskConflictError)):
        _retry(developer, original, wrong_scope)
    with pytest.raises((ValueError, TaskConflictError)):
        _retry(developer, original, _CHECKS)
    active = find_pilot_tester_run(task_id=original.task_id)
    assert active is not None and active.run == original and active.state == "blocked"


def test_only_one_retry_survives_concurrent_requests(developer_project: Path) -> None:
    developer, original = _blocked_run(developer_project)
    barrier = Barrier(2)

    def claim() -> PilotTesterRun | None:
        barrier.wait(timeout=5)
        try:
            return _retry(developer, original)
        except TaskConflictError:
            return None

    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = (workers.submit(claim), workers.submit(claim))
        runs = [value for future in futures if (value := future.result(timeout=15)) is not None]
    assert len(runs) == 1
    archived = read_pilot_test_retry(runs[0])
    assert archived is not None and archived[0].run == original
