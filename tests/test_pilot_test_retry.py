"""隔离任务库验证技术续测只替换当前独测指针并保留原证据。"""

import json
import os
import subprocess
import sys
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from typing import Literal

import pytest
from pydantic import ValidationError
from test_pilot_developer import (
    _OTHER,
    _OWNER,
    _PATH,
    _commit_file,
    _complete,
    _ready_test_worktree,
    _test_report,
)
from test_pilot_developer import developer_project as developer_project

from workbench.agents.pilot_tester import PilotTestResult
from workbench.workflow import pilot_test_checks as mailbox
from workbench.workflow.pilot_developer import PilotDeveloperRun
from workbench.workflow.pilot_repair import reserve_pilot_repair
from workbench.workflow.pilot_review import claim_pilot_review
from workbench.workflow.pilot_state import read_pilot_state
from workbench.workflow.pilot_test_checks import PilotApprovedCheck, open_pilot_test_checks
from workbench.workflow.pilot_tester import (
    PilotTesterRun,
    PilotTestRetry,
    claim_pilot_test_retry,
    claim_pilot_tester,
    find_pilot_test_progress,
    find_pilot_tester_run,
    read_pilot_test_retry,
    record_pilot_tester_stage,
)
from workbench.workflow.task_store import TaskConflictError, lock_task_store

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
_FIRST_FAILURE = _PASSED[0].model_copy(update={"outcome": "failed"})
_SECOND_TIMEOUT = _TIMEOUT.model_copy(update={"check_id": "case1"})


def _record(
    run: PilotTesterRun,
    results: tuple[PilotTestResult, ...],
    status: Literal["blocked", "passed", "failed"] = "blocked",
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
    project: Path,
    results: tuple[PilotTestResult, ...] = (*_PASSED, _TIMEOUT),
    *,
    checks: tuple[PilotApprovedCheck, ...] = _CHECKS,
) -> tuple[PilotDeveloperRun, PilotTesterRun]:
    (project / ".git/info/exclude").write_text("/output/temp/*\n", encoding="utf-8")
    developer = _ready_test_worktree(project)
    run = claim_pilot_tester(
        developer_run=developer,
        check_ids=tuple(check.check_id for check in checks),
        authorized=True,
        role_available=True,
    )
    with open_pilot_test_checks(run, checks):
        record_pilot_tester_stage(run=run, status="started")
    _record(run, results)
    return developer, run


def _retry(
    developer: PilotDeveloperRun,
    original: PilotTesterRun,
    checks: Sequence[PilotApprovedCheck] = _RETRY_CHECKS,
    *,
    interrupted: bool = False,
) -> PilotTesterRun:
    return claim_pilot_test_retry(
        developer_run=developer,
        checks=checks,
        retry=PilotTestRetry(
            blocked_call_id=original.call_id,
            execution_stopped=True,
            recovery_verified=True,
            recover_interrupted=interrupted,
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
    with pytest.raises(TaskConflictError, match="预算"):
        _record(run, (*_PASSED, restarted[-1].model_copy(update={"timeout_seconds": 90})), "passed")
    _record(run, restarted, "passed")
    signed = find_pilot_tester_run(task_id=run.task_id)
    assert signed is not None and signed.state == "passed" and signed.results == restarted
    assert read_pilot_test_retry(run) == archived


@pytest.mark.parametrize(
    "results",
    [
        (*_PASSED, PilotTestResult(check_id="case4", outcome="unverified", timeout_seconds=90)),
        (*_PASSED, PilotTestResult(check_id="case4", outcome="failed", timeout_seconds=90)),
    ],
)
def test_missing_or_nonrecoverable_evidence_preserves_original_run(
    developer_project: Path, results: tuple[PilotTestResult, ...]
) -> None:
    developer, original = _blocked_run(developer_project, results)
    with pytest.raises(TaskConflictError, match="技术诊断|已确认失败"):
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


def _claimed_run(
    project: Path, checks: tuple[PilotApprovedCheck, ...] = _CHECKS[:2]
) -> tuple[PilotDeveloperRun, PilotTesterRun]:
    (project / ".git/info/exclude").write_text("/output/temp/*\n", encoding="utf-8")
    developer = _ready_test_worktree(project)
    return developer, claim_pilot_tester(
        developer_run=developer,
        check_ids=tuple(check.check_id for check in checks),
        checks=checks,
        authorized=True,
        role_available=True,
    )


@pytest.mark.parametrize("status", ["passed", "failed", "blocked"])
def test_external_receipt_requires_actual_bound_budget_at_signing_and_reuse(
    developer_project: Path, status: Literal["passed", "failed", "blocked"]
) -> None:
    checks = _CHECKS[-1:]
    developer, run = _claimed_run(developer_project, checks)
    with open_pilot_test_checks(run, checks):
        record_pilot_tester_stage(run=run, status="started")
    result = (
        _TIMEOUT
        if status == "blocked"
        else PilotTestResult(check_id="case4", outcome=status, timeout_seconds=90)
    )
    short = result.model_copy(update={"timeout_seconds": 1})
    for wrong in (short, result.model_copy(update={"timeout_seconds": None})):
        with pytest.raises(TaskConflictError, match="预算"):
            _record(run, (wrong,), status)
    active = find_pilot_tester_run(task_id=run.task_id)
    assert active and active.state == "started" and active.results is None
    assert find_pilot_test_progress(task_id=run.task_id) == ()
    _record(run, (result,), status)
    mailbox.verify_pilot_check_plan(run, checks)

    # 旧宿主可能在无进度时已经签收了错误时限。按原清单重入仍须拒绝。
    with lock_task_store() as db, db:
        db.execute(
            "UPDATE pilot_tester_runs SET results=? WHERE call_id=?",
            (json.dumps([short.model_dump()]), run.call_id),
        )
    with pytest.raises(TaskConflictError, match="预算"):
        mailbox.verify_pilot_check_plan(run, checks)
    if status == "passed":
        with pytest.raises(TaskConflictError, match="预算"):
            claim_pilot_review(run)
        commit = _commit_file(developer_project, _PATH, "candidate")
        with pytest.raises(TaskConflictError, match="预算"):
            _complete(developer, commit)
    elif status == "failed":
        with pytest.raises(TaskConflictError, match="预算"):
            reserve_pilot_repair(
                run, diagnosis="模拟断言失败", authorized=True, execution_stopped=True
            )
    else:
        with pytest.raises(TaskConflictError, match="预算"):
            _retry(developer, run, (replace(checks[0], timeout_seconds=2),))


def test_external_budget_matches_by_id_with_default_explicit_and_frontend_checks(
    developer_project: Path,
) -> None:
    plan = (
        _CHECKS[0],
        replace(_CHECKS[1], timeout_seconds=120),
        PilotApprovedCheck("ui", "frontend_types"),
    )
    _, run = _claimed_run(developer_project, plan)
    record_pilot_tester_stage(run=run, status="started")
    ui = PilotTestResult(check_id="ui", outcome="passed")
    explicit = _PASSED[1].model_copy(update={"timeout_seconds": 120})
    wrong = (ui.model_copy(update={"timeout_seconds": 90}), explicit, _PASSED[0])
    with pytest.raises(TaskConflictError, match="预算"):
        _record(run, wrong, "passed")
    with pytest.raises(TaskConflictError, match="预算"):
        _record(
            run, (*wrong[:2], _PASSED[0].model_copy(update={"timeout_seconds": None})), "passed"
        )
    results = (ui, explicit, _PASSED[0])
    _record(run, results, "passed")
    mailbox.verify_pilot_check_plan(run, plan)
    active = find_pilot_tester_run(task_id=run.task_id)
    assert active and active.state == "passed" and active.results == results


def test_incomplete_external_receipt_cannot_prove_the_budget(developer_project: Path) -> None:
    _, run = _claimed_run(developer_project)
    record_pilot_tester_stage(run=run, status="started")
    with pytest.raises(TaskConflictError, match="预算"):
        _record(run, (_PASSED[0].model_copy(update={"outcome": "failed"}),), "failed")
    with pytest.raises(TaskConflictError, match="预算"):
        _record(run, (_PASSED[0],))
    active = find_pilot_tester_run(task_id=run.task_id)
    assert active and active.state == "started" and active.results is None


def test_unbound_legacy_receipt_remains_readable_but_cannot_prove_a_budget(
    developer_project: Path,
) -> None:
    _, run = _claimed_run(developer_project)
    record_pilot_tester_stage(run=run, status="started")
    with lock_task_store() as db, db:
        db.execute("DELETE FROM pilot_test_progress WHERE call_id=?", (run.call_id,))
        db.execute(
            "UPDATE pilot_tester_runs SET progress_digest=NULL WHERE call_id=?", (run.call_id,)
        )
    _record(run, _PASSED[:2], "passed")
    original = find_pilot_tester_run(task_id=run.task_id)
    assert original and original.state == "passed" and original.results == _PASSED[:2]
    with pytest.raises(TaskConflictError, match="预算"):
        mailbox.verify_pilot_check_plan(run, _CHECKS[:2])
    assert find_pilot_tester_run(task_id=run.task_id) == original


@pytest.mark.parametrize("partial_failure", [False, True])
def test_partial_mailbox_progress_can_sign_a_block_but_cannot_retry(
    developer_project: Path, monkeypatch: pytest.MonkeyPatch, partial_failure: bool
) -> None:
    developer, run = _claimed_run(developer_project)
    with open_pilot_test_checks(run, _CHECKS[:2]) as session:
        record_pilot_tester_stage(run=run, status="started")
        session.activate()
        wrong = _PASSED[0].model_copy(update={"timeout_seconds": 1})
        with pytest.raises(TaskConflictError, match="预算"):
            mailbox._save_check_result(run, _OWNER, _CHECKS[:2], wrong)
        actual = (
            _PASSED[0].model_copy(update={"outcome": "failed"}) if partial_failure else _PASSED[0]
        )
        monkeypatch.setattr(mailbox, "_execute_check", lambda *_: actual)
        assert mailbox.main((session.name, "case0")) == 0
    _record(run, session.verified_results, "failed" if partial_failure else "blocked")
    active = find_pilot_tester_run(task_id=run.task_id)
    assert active and active.state == "blocked" and active.results == (actual,)
    with pytest.raises(TaskConflictError, match="返修只接受"):
        reserve_pilot_repair(run, diagnosis="模拟断言失败", authorized=True, execution_stopped=True)
    with pytest.raises(TaskConflictError, match="缺少完整逐项证据"):
        _retry(developer, run, _CHECKS[:2])


@pytest.mark.parametrize("interrupted", [False, True])
def test_only_one_retry_survives_concurrent_requests(
    developer_project: Path, interrupted: bool
) -> None:
    developer, original = (_claimed_run if interrupted else _blocked_run)(developer_project)
    barrier = Barrier(2)

    def claim() -> PilotTesterRun | None:
        barrier.wait(timeout=5)
        try:
            return _retry(
                developer,
                original,
                _CHECKS[:2] if interrupted else _RETRY_CHECKS,
                interrupted=interrupted,
            )
        except TaskConflictError:
            return None

    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = (workers.submit(claim), workers.submit(claim))
        runs = [value for future in futures if (value := future.result(timeout=15)) is not None]
    assert len(runs) == 1
    archived = read_pilot_test_retry(runs[0])
    assert archived is not None and archived[0].run == original
    assert archived[0].state == ("claimed" if interrupted else "blocked")


def test_recovery_requires_confirmations_owner_candidate_and_original_plan(
    developer_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    developer, run = _claimed_run(developer_project)
    original = find_pilot_tester_run(task_id=run.task_id)
    for key in ("execution_stopped", "recovery_verified"):
        with pytest.raises(ValidationError):
            PilotTestRetry.model_validate(
                {
                    "blocked_call_id": run.call_id,
                    "execution_stopped": True,
                    "recovery_verified": True,
                    "recover_interrupted": True,
                    key: False,
                }
            )
    with pytest.raises(TaskConflictError):
        _retry(developer, run, _CHECKS[:2])
    with monkeypatch.context() as context:
        context.setenv("CODEX_THREAD_ID", _OTHER)
        with pytest.raises(PermissionError):
            _retry(developer, run, _CHECKS[:2], interrupted=True)
        with pytest.raises(PermissionError):
            find_pilot_test_progress(task_id=run.task_id)
    with open_pilot_test_checks(run, _CHECKS[:2]), pytest.raises(TaskConflictError):
        _retry(developer, run, _CHECKS[:2], interrupted=True)
    for changed in (
        PilotApprovedCheck("case1", "pytest", (_TARGET,)),
        PilotApprovedCheck("case1", "pytest", _CHECKS[1].targets, timeout_seconds=180),
    ):
        with pytest.raises((TaskConflictError, ValueError)):
            _retry(developer, run, (_CHECKS[0], changed), interrupted=True)
    (developer_project / _PATH).write_text("drift", encoding="utf-8")
    with pytest.raises(TaskConflictError):
        _retry(developer, run, _CHECKS[:2], interrupted=True)
    assert find_pilot_tester_run(task_id=run.task_id) == original


def _run_resumed_checks(
    resumed: PilotTesterRun,
    monkeypatch: pytest.MonkeyPatch,
    *,
    first_missing: int,
    checks: tuple[PilotApprovedCheck, ...] = _CHECKS[:2],
) -> tuple[PilotTestResult, ...]:
    calls = []

    def check(root: Path, targets: list[str]) -> str:
        calls.append(tuple(targets))
        return f"{targets[0]}: 1 passed"

    monkeypatch.setitem(mailbox._PYTHON, "pytest", check)
    with open_pilot_test_checks(resumed, checks) as session:
        record_pilot_tester_stage(run=resumed, status="started")
        with pytest.raises(TaskConflictError, match="信箱"):
            _record(resumed, _PASSED[: len(checks)], "passed")
        session.activate()
        for check_id in resumed.check_ids:
            assert mailbox.main((session.name, check_id)) == 0
    assert calls == [item.targets for item in checks[first_missing:]]
    return session.verified_results


@pytest.mark.parametrize(
    ("check", "reason"),
    [
        (_CHECKS[1], "timeout"),
        (replace(_CHECKS[1], timeout_seconds=220), "timeout"),
        (PilotApprovedCheck("case1", "frontend_tests"), "timeout"),
        (_CHECKS[1], "evidence_unavailable"),
        (_CHECKS[1], None),
    ],
)
def test_recovery_obeys_existing_technical_retry_limits(
    developer_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    check: PilotApprovedCheck,
    reason: Literal["timeout", "evidence_unavailable"] | None,
) -> None:
    plan = (_CHECKS[0], check, _CHECKS[2])
    developer, run = _claimed_run(developer_project, plan)
    result = PilotTestResult(
        check_id=check.check_id,
        outcome="unverified",
        reason=reason,
        timeout_seconds=mailbox._effective_timeout(check),
    )
    with monkeypatch.context() as context, open_pilot_test_checks(run, plan) as session:
        context.setattr(
            mailbox, "_execute_check", lambda _, c: result if c == check else _PASSED[0]
        )
        record_pilot_tester_stage(run=run, status="started")
        session.activate()
        for item in plan[:2]:
            assert mailbox.main((session.name, item.check_id)) == 0
    assert find_pilot_test_progress(task_id=run.task_id) == (_PASSED[0], result)
    with pytest.raises(TaskConflictError):
        _retry(developer, run, plan, interrupted=True)
    increased = 221 if result.timeout_seconds == 220 else 180
    improved = (plan[0], replace(check, timeout_seconds=increased), plan[2])
    if reason != "timeout" or result.timeout_seconds != 90:
        with pytest.raises((TaskConflictError, ValueError)):
            _retry(developer, run, improved, interrupted=True)
        active = find_pilot_tester_run(task_id=run.task_id)
        assert active is not None and active.run == run and active.state == "started"
        return
    for index in (0, 2):
        changed = list(improved)
        changed[index] = replace(plan[index], timeout_seconds=120)
        with pytest.raises(TaskConflictError):
            _retry(developer, run, changed, interrupted=True)
    resumed = _retry(developer, run, improved, interrupted=True)
    results = _run_resumed_checks(resumed, monkeypatch, first_missing=1, checks=improved)
    assert results == (
        _PASSED[0],
        _PASSED[1].model_copy(update={"timeout_seconds": 180}),
        _PASSED[2],
    )
    _record(resumed, results, "passed")


def test_recovery_detects_lost_progress_but_legacy_run_rechecks_all(
    developer_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    developer, run = _claimed_run(developer_project)
    record_pilot_tester_stage(run=run, status="started")
    with lock_task_store() as db, db:
        assert (
            db.execute("DELETE FROM pilot_test_progress WHERE call_id=?", (run.call_id,)).rowcount
            == 1
        )
    with pytest.raises(TaskConflictError):
        _retry(developer, run, _CHECKS[:2], interrupted=True)

    # 旧版有批准清单，但从未建立逐项进度和摘要。
    with lock_task_store() as db, db:
        db.execute(
            "UPDATE pilot_tester_runs SET progress_digest=NULL WHERE call_id=?", (run.call_id,)
        )
    resumed = _retry(developer, run, _CHECKS[:2], interrupted=True)
    archived = read_pilot_test_retry(resumed)
    assert archived is not None and archived[0].state == "started" and archived[0].results is None
    results = _run_resumed_checks(resumed, monkeypatch, first_missing=0)
    assert results == _PASSED[:2]
    _record(resumed, results, "passed")


@pytest.mark.parametrize("outcome", ["passed", "failed"])
def test_host_exit_before_reply_recovers_only_missing_checks(
    developer_project: Path,
    outcome: Literal["passed", "failed"],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    developer, original = _claimed_run(developer_project)
    # 独立进程在第一项回显前退出，跳过会话关闭和正式签收。
    monkeypatch.setenv("JOBPILOT_TEST_PRIVATE", "fixture")
    script = """
import os, sys
from pathlib import Path
from backend import config
from workbench.workflow import pilot_developer, task_store, pilot_test_checks as checks
from workbench.workflow.pilot_tester import PilotTesterRun, record_pilot_tester_stage
from workbench.tools.tool_scope import ToolError

if "JOBPILOT_TEST_PRIVATE" in os.environ:
    raise SystemExit(25)
root = pilot_developer._ROOT = Path(sys.argv[1])
task_store._get_task_path = lambda: root.parent / "tasks.sqlite3"
config._development = config.DevelopmentSettings(
    enabled=True, allow_writes=True, logging=config.DevelopmentLogSettings(directory=root.parent)
)
run = PilotTesterRun.model_validate_json(sys.argv[2])
plan = tuple(checks.PilotApprovedCheck(name, "pytest", (f"tests/test_example.py::test_{name}",))
             for name in run.check_ids)
write = checks._write_marker
def interrupt(path, descriptor, name):
    if name.startswith("reply-"):
        os._exit(23 if name.endswith("-" + sys.argv[3]) else 24)
    write(path, descriptor, name)
def execute(project, targets):
    if sys.argv[3] == "failed":
        raise ToolError("check_failed", "1 failed", 1)
    return f"{targets[0]}: 1 passed"
checks._PYTHON["pytest"] = execute
checks._write_marker = interrupt
with checks.open_pilot_test_checks(run, plan) as session:
    record_pilot_tester_stage(run=run, status="started")
    session.activate()
    checks.main((session.name, run.check_ids[0]))
"""
    child_env = {
        key: os.environ[key]
        for key in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR")
        if key in os.environ
    } | {"CODEX_THREAD_ID": _OWNER}
    exit_code = subprocess.run(
        [sys.executable, "-c", script, str(developer_project), original.model_dump_json(), outcome],
        env=child_env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=30,
        check=False,
    ).returncode
    assert exit_code == 23
    first = PilotTestResult(check_id="case0", outcome=outcome, timeout_seconds=90)
    assert find_pilot_test_progress(task_id=original.task_id) == (first,)
    active = find_pilot_tester_run(task_id=original.task_id)
    assert active is not None and active.state == "started" and active.results is None
    with pytest.raises((ValueError, TaskConflictError)):
        _record(original, _PASSED[:2], "passed")
    resumed = _retry(developer, original, _CHECKS[:2], interrupted=True)
    archived = read_pilot_test_retry(resumed)
    assert archived is not None and archived[0].run == original
    assert archived[0].state == "started" and archived[0].results == (first,)
    # 归档内容被替换时，不能凭伪造的通过项少执行一次检查。
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        forged = archived[0].model_copy(update={"results": _PASSED[:2]})
        db.execute(
            "UPDATE pilot_test_retries SET original_snapshot=? WHERE retry_call_id=?",
            (forged.model_dump_json(), resumed.call_id),
        )
        with pytest.raises(TaskConflictError):
            read_pilot_test_retry(resumed)
        db.rollback()
    with pytest.raises(TaskConflictError):
        record_pilot_tester_stage(run=original, status="interrupted", execution_stopped=True)
    with pytest.raises(TaskConflictError):
        mailbox._save_check_result(original, _OWNER, _CHECKS[:2], _PASSED[1])
    with pytest.raises(TaskConflictError):
        _retry(developer, resumed, _CHECKS[:2], interrupted=True)
    results = _run_resumed_checks(resumed, monkeypatch, first_missing=1)
    assert results == (first, _PASSED[1])
    if outcome == "failed":
        with pytest.raises((ValueError, TaskConflictError)):
            _record(resumed, _PASSED[:2], "passed")
    _record(resumed, results, outcome)
    final = find_pilot_tester_run(task_id=original.task_id)
    assert final is not None and final.state == outcome and final.run == resumed
    assert read_pilot_test_retry(resumed) == archived


@pytest.mark.parametrize(
    ("status", "expected", "reason"),
    [
        ("failed", (_FIRST_FAILURE, _SECOND_TIMEOUT), "mixed.timeout"),
        ("blocked", (_FIRST_FAILURE, _SECOND_TIMEOUT), "mixed.timeout"),
        ("failed", (_FIRST_FAILURE,), "evidence.mixed"),
        ("blocked", (_FIRST_FAILURE,), "evidence.mixed"),
        ("blocked", (_FIRST_FAILURE, _PASSED[1]), None),
        ("blocked", (_PASSED[1],), None),
    ],
    ids=[
        "failed-timeout",
        "blocked-timeout",
        "failed-missing",
        "blocked-missing",
        "complete",
        "omitted-failure",
    ],
)
def test_recovery_keeps_prior_failure(
    developer_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: Literal["failed", "blocked"],
    expected: tuple[PilotTestResult, ...],
    reason: str | None,
) -> None:
    checks = _CHECKS[:2]
    developer, original = _claimed_run(developer_project, checks)
    with open_pilot_test_checks(original, checks) as session:
        record_pilot_tester_stage(run=original, status="started")
        monkeypatch.setattr(mailbox, "_execute_check", lambda *_: _FIRST_FAILURE)
        session.activate()
        assert mailbox.main((session.name, "case0")) == 0

    resumed = _retry(developer, original, checks, interrupted=True)

    def remaining(_: Path, check: PilotApprovedCheck) -> PilotTestResult:
        assert check.check_id == "case1"
        return expected[-1]

    monkeypatch.setattr(mailbox, "_execute_check", remaining)
    with open_pilot_test_checks(resumed, checks) as session:
        record_pilot_tester_stage(run=resumed, status="started")
        session.activate()
        for item in expected:
            assert mailbox.main((session.name, item.check_id)) == 0
    results = session.verified_results
    assert results == expected
    if reason is None:
        with pytest.raises(ValueError, match="中断恢复不能覆盖已确认失败"):
            _record(resumed, results, status)
        current = find_pilot_tester_run(task_id=original.task_id)
        assert current and current.state == "started" and current.results is None
        return
    _record(resumed, results, status)
    state = read_pilot_state(developer)
    assert state.test and state.test.state == "blocked" and state.test.results == results
    assert state.reason == reason
    assert state.phase == "tester" and state.recovery == "manual_check"
    with pytest.raises(TaskConflictError, match="返修只接受"):
        reserve_pilot_repair(
            resumed, diagnosis="模拟断言失败", authorized=True, execution_stopped=True
        )
    with pytest.raises(TaskConflictError):
        _retry(developer, resumed, checks)
