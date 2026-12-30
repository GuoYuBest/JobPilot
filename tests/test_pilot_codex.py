"""直连开发只提交候选，不授予工作台开发权限。"""

import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from pathlib import Path
from threading import Barrier
from typing import Any
from unittest.mock import Mock

import pytest
from test_pilot_developer import (
    _FINISH,
    _MANAGER,
    _OTHER,
    _PATH,
    _approve,
    _commit_file,
    _complete,
    _direct,
    _freeze_roles,
    _handoff,
    _ready_test_worktree,
)
from test_pilot_developer import developer_project as developer_project
from test_pilot_workflow import _call, _fake_tester, _request

from workbench.agents.pilot_tester import PilotTestResult
from workbench.workflow import entry, pilot_quality, pilot_quality_bridge, pilot_workflow
from workbench.workflow.pilot_codex import (
    ManualRepairApproval,
    find_manual_repair,
    return_codex_candidate,
    submit_codex_candidate,
)
from workbench.workflow.pilot_developer import PilotDeveloperRun
from workbench.workflow.pilot_native_run import _native_round
from workbench.workflow.pilot_review import PilotReviewRun, find_pilot_review
from workbench.workflow.task_store import TaskConflictError, lock_task_store
from workbench.workflow.workspace_write import workspace_write


def _submit(
    *,
    previous: PilotDeveloperRun | None = None,
    authorized: bool = True,
    stopped: bool = True,
    **updates: object,
) -> PilotDeveloperRun:
    return submit_codex_candidate(
        decision=_FINISH,
        manager_report=_MANAGER,
        handoff=_handoff().model_copy(update=updates),
        authorized=authorized,
        execution_stopped=stopped,
        expected_call_id=previous.call_id if previous else None,
    )


@pytest.fixture
def direct(developer_project: Path) -> PilotDeveloperRun:
    (developer_project / ".git/info/exclude").write_text("/output/tests/*\n", encoding="utf-8")
    _direct(_approve(), _handoff())
    (developer_project / _PATH).write_text("candidate", encoding="utf-8")
    return _submit()


@pytest.mark.parametrize("status", ["completed", "blocked", "failed", "interrupted"])
def test_direct_terminal_requires_original_start(
    developer_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: entry._CodexStage,
) -> None:
    decision = _approve()
    with pytest.raises(TaskConflictError, match="开工"):
        entry.record_pilot_codex_stage(decision=decision, status=status, authorized=True)
    _direct(decision, _handoff())
    log = tmp_path / "llm.jsonl"
    before = log.read_bytes()
    wrong = decision.model_copy(update={"task_id": _OTHER})
    with pytest.raises(TaskConflictError, match="开工"):
        entry.record_pilot_codex_stage(decision=wrong, status=status, authorized=True)
    missing = tmp_path / "missing.sqlite3"
    with monkeypatch.context() as patch:
        patch.setattr("workbench.workflow.task_store._get_task_path", lambda: missing)
        with pytest.raises(TaskConflictError, match="开工"):
            entry.record_pilot_codex_stage(decision=decision, status=status, authorized=True)
    assert not missing.exists()
    assert log.read_bytes() == before
    entry.record_pilot_codex_stage(decision=decision, status="interrupted", authorized=True)


def test_direct_completion_requires_submission(developer_project: Path, tmp_path: Path) -> None:
    _direct(_approve(), _handoff())
    (developer_project / _PATH).write_text("candidate", encoding="utf-8")
    with pytest.raises(TaskConflictError, match="须先送验"):
        entry.record_pilot_codex_stage(decision=_FINISH, status="completed", authorized=True)
    assert "pilot.codex.completed" not in (tmp_path / "llm.jsonl").read_text("utf8")
    run = _submit()
    assert entry.find_pilot_developer_run(task_id=run.task_id) == run


def test_legacy_direct_completion(developer_project: Path, tmp_path: Path) -> None:
    _direct(_approve(), _handoff())
    with lock_task_store() as db, db:
        db.execute("DROP TABLE pilot_acceptance")
    with pytest.raises(TaskConflictError, match="缺少"):
        entry.record_pilot_codex_stage(decision=_FINISH, status="completed", authorized=True)
    with lock_task_store() as db, db:
        db.execute("ALTER TABLE pilot_developer_runs DROP COLUMN acceptance_digest")
    entry.record_pilot_codex_stage(decision=_FINISH, status="completed", authorized=True)
    assert "pilot.codex.completed" in (tmp_path / "llm.jsonl").read_text("utf8")
    with pytest.raises(TaskConflictError):
        _submit()


@pytest.mark.parametrize("status", ["blocked", "failed", "interrupted"])
def test_direct_end_prevents_submission(developer_project: Path, status: entry._CodexStage) -> None:
    _direct(_approve(), _handoff())
    (developer_project / _PATH).write_text("candidate", encoding="utf-8")
    entry.record_pilot_codex_stage(decision=_FINISH, status=status, authorized=True)
    with pytest.raises(TaskConflictError):
        _submit()
    with pytest.raises(TaskConflictError):
        entry.record_pilot_codex_stage(decision=_FINISH, status="completed", authorized=True)
    assert entry.find_pilot_developer_run(task_id=_FINISH.task_id) is None


def test_codex_failure_releases_workspace(
    direct: PilotDeveloperRun, developer_project: Path, tmp_path: Path
) -> None:
    entry.record_pilot_developer_stage(run=direct, status="failed", execution_stopped=True)
    with workspace_write(developer_project, "f" * 32):
        log = (tmp_path / "llm.jsonl").read_text("utf-8")
        assert json.loads(log.splitlines()[-1])["event"] == "pilot.codex.failed"


def _accept(
    run: PilotDeveloperRun, workflow: bool, native: bool = True, **flags: object
) -> dict[str, Any]:
    request = json.load(_request(run))
    request.pop("developer_available")
    if not workflow:
        request.pop("review_scope")
    source, output = StringIO(json.dumps(request | flags) + "\n"), StringIO()
    pilot_quality_bridge.serve_pilot_quality(
        source, output, pilot_workflow=workflow, native_tester=native and not workflow
    )
    result: dict[str, Any] = json.loads(output.getvalue())
    assert result["event"] == "finished"
    return result


@pytest.mark.parametrize("workflow", [True, False])
def test_native_requires_developer(
    developer_project: Path, monkeypatch: pytest.MonkeyPatch, workflow: bool
) -> None:
    run = _ready_test_worktree(developer_project)
    log = developer_project.parent / "llm.jsonl"
    before = log.read_bytes()
    with pytest.raises(PermissionError):
        return_codex_candidate(run=run, authorized=False, execution_stopped=True)
    assert log.read_bytes() == before
    launch = Mock(side_effect=AssertionError)
    monkeypatch.setattr(pilot_workflow, "preflight_pilot_tester", launch)
    monkeypatch.setattr(pilot_quality_bridge, "run_pilot_native_role", launch)
    with pytest.raises(PermissionError):
        _accept(run, workflow)
    with pytest.raises(PermissionError):
        _accept(run, workflow, developer_available=False)
    with pytest.raises(ValueError):
        _accept(run, workflow, developer_available=1)
    launch.assert_not_called()
    assert entry.find_pilot_tester_run(task_id=run.task_id) is None


def test_codex_blocks_drift_and_duplicate_claims(
    developer_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _direct(_approve(), _handoff())
    (developer_project / _PATH).write_text("candidate", encoding="utf-8")
    extra = developer_project / "outside.md"
    with monkeypatch.context() as other, pytest.raises(PermissionError):
        other.setenv("CODEX_THREAD_ID", _OTHER)
        _submit(authorized=False)
    with pytest.raises(ValueError):
        _submit(task_id=_OTHER, authorized=False)
    with pytest.raises(PermissionError):
        _submit(authorized=False)
    with pytest.raises(PermissionError):
        _submit(stopped=False)
    with pytest.raises(TaskConflictError):
        _submit(allowed_paths=(_PATH, extra.name))
    with pytest.raises(TaskConflictError):
        _submit(baseline_commit="0" * 40)
    extra.touch()
    with pytest.raises(ValueError, match="范围外"):
        _submit()
    log = (tmp_path / "llm.jsonl").read_text("utf-8")
    rows = [json.loads(line) for line in log.splitlines()]
    assert [(r["request_id"], r["event"]) for r in rows[1:]] == [
        (_FINISH.task_id, f"pilot.launch.{key}.blocked")
        for key in ("permission", "permission", "paths", "baseline", "paths")
    ]
    assert all(raw not in log for raw in (extra.name, _OTHER, "0" * 40))
    assert entry.find_pilot_developer_run(task_id=_FINISH.task_id) is None
    with workspace_write(developer_project, "f" * 32):
        extra.unlink()
    direct = _submit()
    with pytest.raises(TaskConflictError):
        _submit()
    with pytest.raises(TaskConflictError):
        entry.record_pilot_codex_stage(decision=_FINISH, status="completed", authorized=True)
    with pytest.raises(TaskConflictError):
        return_codex_candidate(run=direct, authorized=True, execution_stopped=True)
    (developer_project / _PATH).write_text("drift", encoding="utf-8")
    with pytest.raises(TaskConflictError, match="送验候选"):
        _call(direct)
    assert entry.find_pilot_tester_run(task_id=direct.task_id) is None


@pytest.mark.parametrize("mode", ["workflow", "native", "stdio"])
def test_preflight_revision_binds_previous_call(
    mode: str,
    direct: PilotDeveloperRun,
    developer_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(pilot_workflow, "preflight_pilot_tester", lambda: True)
    monkeypatch.setattr(
        pilot_quality,
        "_execute_check",
        lambda *_: PilotTestResult(check_id="fixed", outcome="failed"),
    )
    checks = [
        {
            "check_id": "fixed",
            "operation": "pytest",
            "targets": ["tests/test_example.py::test_one"],
            "before_tester_claim": True,
        }
    ]
    result = _accept(direct, mode == "workflow", mode == "native", checks=checks)
    assert result["status"] == "preflight_blocked"
    assert entry.find_pilot_tester_run(task_id=direct.task_id) is None
    log = (tmp_path / "llm.jsonl").read_text("utf-8")
    assert log.count("pilot.preflight.initial.failed.blocked") == 1
    (developer_project / _PATH).write_text("new tree", encoding="utf-8")
    with pytest.raises(TaskConflictError, match="调用已变化"):
        _submit()
    assert entry.find_pilot_developer_run(task_id=direct.task_id) == direct
    updated = _submit(previous=direct)
    assert direct.task_id == updated.task_id and direct.call_id != updated.call_id
    with pytest.raises(TaskConflictError):
        _call(updated)


def _assert_returned(run: PilotDeveloperRun) -> None:
    state = entry.read_pilot_state(run)
    assert state.phase == "repair"
    assert state.recovery == "submit_new_candidate"
    assert state.reason == "codex_returned"


@pytest.mark.parametrize("test_failed", [True, False])
@pytest.mark.parametrize("exhaust", [True, False])
def test_bound_revision_rechecks_authorization_and_evidence(
    direct: PilotDeveloperRun,
    developer_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    test_failed: bool,
    exhaust: bool,
) -> None:
    def review(
        task_id: str, *, run: PilotReviewRun, on_started: Callable[[], None], **_: object
    ) -> str:
        assert task_id == direct.task_id
        on_started()
        first = run.developer_call_id == direct.call_id
        return json.dumps(
            run.model_dump()
            | {
                "status": "defects" if first else "passed",
                "summary": f"{_PATH} | 第二行遗漏错误说明，调用方无法恢复" if first else "补齐说明",
            }
        )

    monkeypatch.setattr(pilot_workflow, "preflight_pilot_tester", lambda: True)
    reviewer = Mock(side_effect=review)
    monkeypatch.setattr(pilot_workflow, "run_pilot_native_role", reviewer)
    log = tmp_path / "llm.jsonl"
    if exhaust:
        _fake_tester(monkeypatch, developer_project, fails=True)
        for n in range(3):
            assert _call(direct)["status"] == "failed"
            assert "pilot.repair.exhausted" not in log.read_text("utf8")
            return_codex_candidate(run=direct, authorized=True, execution_stopped=True)
            _assert_returned(direct)
            (developer_project / _PATH).write_text(str(n), "utf8")
            direct = _submit(previous=direct)
    tester = _fake_tester(monkeypatch, developer_project, fails=test_failed)
    _freeze_roles("pilot_developer")
    if not test_failed:
        partial = _accept(direct, False)
        assert partial["status"] == "passed_waiting_review"
        assert partial["acceptance"]["A1"] == {
            "checks": {"fixed": "passed"},
            "review_passed": False,
        }
        reviewer.assert_not_called()
        assert _accept(direct, True)["status"] == "review_defects"
    result = _call(direct, developer_available=False)
    assert result["status"] == ("failed" if test_failed else "review_defects")
    assert _call(direct) == result
    audit = find_pilot_review(direct.task_id)
    old = entry.find_pilot_tester_run(task_id=direct.task_id)
    assert old is not None
    if test_failed:
        assert old.state == "failed" and audit is None
        reviewer.assert_not_called()
    else:
        assert audit is not None and audit.defect
        reviewer.assert_called_once()
        with pytest.raises(TaskConflictError, match="不能认领工作台返修"):
            entry.review_pilot_audit_defect(
                test_run=old.run, review_run=audit.run, authorized=True, execution_stopped=True
            )
    assert not entry.find_pilot_repair_history(task_id=direct.task_id)
    tester.assert_called_once()
    approval = ManualRepairApproval(
        approval_id="f" * 32,
        confirmed=True,
        test=old.run,
        review_call_id=audit.run.call_id if audit else None,
    )

    def resume(run: PilotDeveloperRun, permit: ManualRepairApproval) -> None:
        return_codex_candidate(run=run, authorized=True, execution_stopped=True, manual=permit)

    if exhaust:
        assert log.read_text("utf8").count("pilot.repair.exhausted") == 1
        initial = log.read_text("utf8")
        with pytest.raises(TaskConflictError, match="上限"):
            return_codex_candidate(run=direct, authorized=True, execution_stopped=True)
        before = log.read_text("utf8")
        assert json.loads(before[len(initial) :])["event"] == "pilot.launch.permission.blocked"
        with monkeypatch.context() as other, pytest.raises(PermissionError):
            other.setenv("CODEX_THREAD_ID", _OTHER)
            return_codex_candidate(run=direct, authorized=False, execution_stopped=True)
        with pytest.raises(PermissionError):
            return_codex_candidate(
                run=direct.model_copy(update={"call_id": _OTHER}),
                authorized=False,
                execution_stopped=True,
            )
        with pytest.raises(PermissionError, match="停止"):
            return_codex_candidate(
                run=direct, authorized=True, execution_stopped=False, manual=approval
            )
        assert log.read_text("utf8") == before
        with pytest.raises(PermissionError):
            return_codex_candidate(
                run=direct, authorized=False, execution_stopped=True, manual=approval
            )
        with pytest.raises(PermissionError):
            resume(direct, approval.model_copy(update={"confirmed": False}))
        added = log.read_text("utf8")[len(before) :]
        assert [json.loads(row)["event"] for row in added.splitlines()] == [
            "pilot.launch.permission.blocked",
            "pilot.launch.permission.blocked",
        ]
        assert approval.approval_id not in added and direct.call_id not in added
        assert entry.find_pilot_tester_run(task_id=direct.task_id) == old
        with monkeypatch.context() as patch:
            patch.setattr(
                "workbench.workflow.pilot_developer.require_pilot_write_access",
                Mock(side_effect=[None, PermissionError]),
            )
            with pytest.raises(PermissionError):
                resume(direct, approval)
            assert "pilot.launch.permission.blocked" in log.read_text("utf8").splitlines()[-1]
        for update in (
            {"test": old.run.model_copy(update={"candidate_tree": "0" * 40})},
            {"review_call_id": "0" * 32},
        ):
            with pytest.raises(TaskConflictError):
                resume(direct, approval.model_copy(update=update))
        assert find_manual_repair(direct) is None
        barrier = Barrier(2)

        def claim() -> bool:
            barrier.wait(timeout=5)
            try:
                resume(direct, approval)
                return True
            except TaskConflictError:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            runs = [pool.submit(claim) for _ in range(2)]
            assert sum(r.result(20) for r in runs) == 1
        _assert_returned(direct)
        returned = log.read_text("utf8")
        with pytest.raises(PermissionError):
            return_codex_candidate(run=direct, authorized=False, execution_stopped=True)
        assert log.read_text("utf8") == returned
        assert entry.find_pilot_tester_run(task_id=direct.task_id) == old
        (developer_project / _PATH).write_text("revised", "utf8")
        updated = _submit(previous=direct)
        _fake_tester(
            monkeypatch, developer_project, fails=True, prior_review=audit.run if audit else None
        )
        assert _call(updated)["status"] == "failed"
        latest = entry.find_pilot_tester_run(task_id=updated.task_id)
        assert latest and latest.run.candidate_tree != old.run.candidate_tree
        with pytest.raises(TaskConflictError, match="上限"):
            return_codex_candidate(run=updated, authorized=True, execution_stopped=True)
        for permit in (
            approval,
            approval.model_copy(update={"test": latest.run, "review_call_id": None}),
        ):
            with pytest.raises(TaskConflictError):
                resume(updated, permit)
        assert find_manual_repair(direct) == approval and find_manual_repair(updated) is None
        assert log.read_text("utf8").count("pilot.codex.manual.started") == 1
        return
    with pytest.raises(TaskConflictError):
        resume(direct, approval)
    reviewer.reset_mock()
    return_codex_candidate(run=direct, authorized=True, execution_stopped=True)
    _assert_returned(direct)
    with pytest.raises(TaskConflictError):
        return_codex_candidate(run=direct, authorized=True, execution_stopped=True)
    with pytest.raises(TaskConflictError, match="同候选"):
        _submit(previous=direct)
    (developer_project / _PATH).write_text("fixed", encoding="utf-8")
    with pytest.raises(PermissionError):
        _submit(stopped=False)
    assert "pilot.launch.permission.blocked" in log.read_text("utf8").splitlines()[-1]
    assert entry.find_pilot_tester_run(task_id=direct.task_id) == old
    with pytest.raises(TaskConflictError, match="调用已变化"):
        _submit()
    repaired = _submit(previous=direct)
    assert repaired.task_id == direct.task_id and repaired.call_id != direct.call_id
    with pytest.raises(TaskConflictError):
        _call(direct)
    tester = _fake_tester(monkeypatch, developer_project, prior_review=audit.run if audit else None)
    current = _call(repaired, developer_available=False)
    assert current["status"] == "review_passed"
    assert current["test_run"]["call_id"] != old.run.call_id
    assert current["test_run"]["candidate_tree"] != result["test_run"]["candidate_tree"]
    assert current["acceptance"]["A1"] == {"checks": {"fixed": "passed"}, "review_passed": True}
    tester.assert_called_once()
    reviewer.assert_called_once()
    test = entry.find_pilot_tester_run(task_id=direct.task_id)
    assert test is not None and _native_round(test.run) == 1
    _complete(repaired, _commit_file(developer_project, _PATH, "fixed"))
    events = [json.loads(line)["event"] for line in log.read_text("utf8").splitlines()]
    assert events[-1] == "pilot.codex.completed" and events.count("pilot.codex.ready") == 2
    assert not any(e.startswith("pilot.developer.") for e in events)
