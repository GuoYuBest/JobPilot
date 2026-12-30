"""在隔离仓库核对 Pilot 状态、图编排和中断恢复。"""

import json
import sys
from collections.abc import Callable
from contextlib import redirect_stdout
from contextvars import Context, copy_context
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from langgraph.config import get_config
from test_pilot_codex import direct as direct
from test_pilot_developer import _OTHER, _PATH, _git, _test_report
from test_pilot_developer import developer_project as developer_project
from test_pilot_repair import _REPAIR, _claim_repair, _publish_repair, _review
from test_pilot_test_checks import _CHECK, _TEST, _record_passed
from test_pilot_workflow import _fake_tester, _request, _retry_request
from test_pilot_workflow import ready as ready

from backend.config import get_development_settings
from workbench.workflow import entry, pilot_graph, pilot_quality, pilot_tester, pilot_workflow
from workbench.workflow import pilot_quality_bridge as bridge
from workbench.workflow import pilot_test_checks as checks
from workbench.workflow.pilot_developer import PilotDeveloperRun
from workbench.workflow.pilot_native_run import PilotNativeRunError
from workbench.workflow.pilot_review import PilotReviewRun
from workbench.workflow.pilot_state import read_pilot_state
from workbench.workflow.pilot_tester import PilotTesterRun, PilotTestRetry, read_pilot_test_retry
from workbench.workflow.task_store import TaskConflictError


def test_state_separates_persisted_progress_from_receipts(
    developer_project: Path, ready: PilotDeveloperRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    initial = read_pilot_state(ready)
    assert initial.developer_run == ready and initial.phase == "preflight"
    assert initial.baseline_commit == _git(developer_project, "rev-parse", "HEAD")
    assert initial.repair_round == 0 and initial.test is None and initial.review is None
    with monkeypatch.context() as foreign:
        foreign.setenv("CODEX_THREAD_ID", _OTHER)
        with pytest.raises(PermissionError):
            read_pilot_state(ready)
    assert read_pilot_state(ready) == initial

    run = entry.claim_pilot_tester(
        developer_run=ready,
        check_ids=(_CHECK.check_id,),
        checks=(_CHECK,),
        authorized=True,
        role_available=True,
    )
    monkeypatch.setitem(checks._PYTHON, "pytest", lambda *_: f"{_TEST}: 1 passed")
    with checks.open_pilot_test_checks(run, (_CHECK,), sandbox_mailbox=True) as session:
        entry.record_pilot_tester_stage(run=run, status="started")
        session.activate()
        assert checks.main((session.name, _CHECK.check_id)) == 0
    pending = read_pilot_state(ready)
    assert pending.phase == "tester" and pending.candidate_tree == run.candidate_tree
    assert pending.test and pending.test.run == run and pending.test.state == "started"
    assert pending.reason == "unknown" and pending.recovery == "verify_original_call"
    assert pending.test.results is None and pending.review is None
    assert pending.progress == session.verified_results
    assert [(item.check_id, item.outcome) for item in pending.progress] == [("python", "passed")]

    _record_passed(run, session)
    passed = read_pilot_state(ready)
    assert passed.phase == "review" and passed.review is None
    assert passed.test and passed.test.state == "passed"
    assert passed.test.results == pending.progress


def _call(
    run: PilotDeveloperRun,
    mode: str = "--pilot-workflow",
    *,
    exit_code: int = 0,
    **updates: object,
) -> dict[str, Any]:
    payload = json.loads(_request(run, **updates).read())
    if mode != "--pilot-workflow":
        del payload["review_scope"]
    output = StringIO()
    with pytest.MonkeyPatch.context() as patch, redirect_stdout(output):
        patch.setattr(sys, "stdin", StringIO(json.dumps(payload) + "\n"))
        assert bridge.main([mode] if mode else []) == exit_code
    if exit_code:
        assert not output.getvalue()
        return {}
    result: dict[str, Any] = json.loads(output.getvalue())
    assert result["event"] == "finished"
    return result


@pytest.fixture
def roles(developer_project: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Mock, Mock, Mock]:
    tester = _fake_tester(monkeypatch, developer_project)
    native = tester.side_effect

    def test(*args: object, **kwargs: object) -> str:
        assert get_config()["metadata"]["langgraph_node"] == "tester"
        return str(native(*args, **kwargs))

    def review(
        task_id: str,
        *,
        stage: str,
        run: PilotReviewRun,
        on_started: Callable[[], None],
        **_: object,
    ) -> str:
        assert get_config()["metadata"]["langgraph_node"] == "review"
        test = entry.find_pilot_tester_run(task_id=task_id)
        assert stage == "reviewer" and test and test.state == "passed"
        assert (
            test.run.call_id == run.test_call_id and test.run.candidate_tree == run.candidate_tree
        )
        on_started()
        return json.dumps(run.model_dump() | {"status": "passed", "summary": "核对同一候选"})

    tester.side_effect = test
    probe = Mock(return_value=True)
    reviewer = Mock(side_effect=review)
    monkeypatch.setattr(entry, "_invoke_pilot", Mock(side_effect=AssertionError("禁止调用模型")))
    monkeypatch.setattr(pilot_workflow, "preflight_pilot_tester", probe)
    monkeypatch.setattr(pilot_workflow, "run_pilot_native_role", reviewer)
    return probe, tester, reviewer


@pytest.mark.parametrize("mode", ["", "--native-tester", "--pilot-workflow"])
def test_cli_preserves_entry_scope_and_never_redispatches(
    developer_project: Path,
    ready: PilotDeveloperRun,
    roles: tuple[Mock, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    probe, tester, reviewer = roles
    (developer_project / ".git/info/exclude").write_text(
        "/output/tests/*\n/output/temp/*\n", encoding="utf-8"
    )

    def stdio(run: PilotTesterRun, mailbox: str, on_started: Callable[[], None]) -> str:
        assert get_config()["metadata"]["langgraph_node"] == "tester"
        on_started()
        with redirect_stdout(StringIO()):
            assert checks.main((mailbox, "fixed")) == 0
        return _test_report(run, results=[{"check_id": "fixed", "outcome": "passed"}])

    host = Mock(side_effect=stdio)
    monkeypatch.setattr(bridge._Host, "test", host)
    _call(ready, mode, exit_code=1, authorized=False)
    assert not read_pilot_state(ready).test
    result = _call(ready, mode)
    assert _call(ready, mode) == result
    full = mode == "--pilot-workflow"
    assert result["status"] == ("review_passed" if full else "passed_waiting_review")
    assert read_pilot_state(ready).phase == ("delivery" if full else "review")
    assert host.call_count == int(not mode) and tester.call_count == int(bool(mode))
    assert probe.call_count == reviewer.call_count == int(full)


@pytest.mark.parametrize("flag", ["--langgraph", "--no-langgraph"])
def test_cli_rejects_removed_flags_before_serving(
    flag: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    serve = Mock()
    monkeypatch.setattr(bridge, "serve_pilot_quality", serve)
    with pytest.raises(SystemExit) as error:
        bridge.main([flag])
    assert error.value.code == 2
    serve.assert_not_called()


def test_python_entry_points_require_graph_without_fallback(
    ready: PilotDeveloperRun,
    roles: tuple[Mock, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe, tester, reviewer = roles
    probe.return_value = False
    graph = Mock(side_effect=RuntimeError("模拟验收图异常"))
    monkeypatch.setattr(pilot_graph, "run_quality_graph", graph)
    request = bridge._WorkflowStart.model_validate_json(_request(ready).read())
    arguments: dict[str, Any] = dict(
        developer_run=ready,
        checks=request.checks,
        authorized=True,
        tester_available=True,
        developer_available=True,
        run_tester=tester,
        run_repair=Mock(),
        diagnose_failure=Mock(),
    )

    def quality(**options: Any) -> None:
        pilot_quality.run_pilot_quality_loop(preflight_tester=probe, **arguments, **options)

    def workflow(**options: Any) -> None:
        pilot_workflow.run_pilot_workflow(
            review_scope=request.review_scope, run_audit_repair=Mock(), **arguments, **options
        )

    def serve(**options: Any) -> None:
        bridge.serve_pilot_quality(_request(ready), StringIO(), pilot_workflow=True, **options)

    for invoke in (quality, workflow, serve):
        for value in (True, False):
            with pytest.raises(TypeError, match="use_langgraph"):
                invoke(use_langgraph=value)
        graph.assert_not_called()
        with pytest.raises(RuntimeError, match="模拟验收图异常"):
            invoke()
        graph.assert_called_once()
        graph.reset_mock()
        probe.assert_not_called()
    tester.assert_not_called()
    reviewer.assert_not_called()


def test_graph_blocked_preflight_cannot_claim(
    ready: PilotDeveloperRun, roles: tuple[Mock, Mock, Mock]
) -> None:
    probe, tester, reviewer = roles
    probe.return_value = False
    result = _call(ready)
    assert result["status"] == "preflight_blocked" and result["test_run"] is None
    blocked = entry.read_pilot_state(ready)
    assert blocked.test is None and blocked.phase == "preflight"
    assert blocked.reason == "environment" and blocked.recovery == "verify_preflight"
    assert blocked.check_manifest and blocked.budget_digest
    probe.assert_called_once()
    tester.assert_not_called()
    reviewer.assert_not_called()


def test_direct_graph_rejects_caller_supplied_steps_and_snapshots(
    direct: PilotDeveloperRun, roles: tuple[Mock, Mock, Mock]
) -> None:
    before = read_pilot_state(direct)
    approved = bridge._WorkflowStart.model_validate_json(_request(direct).read()).checks
    forged = SimpleNamespace(snapshot=None, tree=before.candidate_tree)
    callbacks = SimpleNamespace(
        direct=True,
        checks=approved,
        retry=None,
        preflight=Mock(return_value=forged),
        test=Mock(return_value=pilot_quality.PilotQualityResult("failed", direct, None)),
    )
    with pytest.raises(TypeError):
        Mock(wraps=pilot_graph.run_quality_graph)(direct, callbacks)
    callbacks.preflight.assert_not_called()
    callbacks.test.assert_not_called()
    assert read_pilot_state(direct) == before


@pytest.mark.parametrize("recover", [False, True])
def test_claim_context_expires_on_interruption_before_initial_or_retry_claim(
    direct: PilotDeveloperRun,
    roles: tuple[Mock, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    recover: bool,
) -> None:
    probe, tester, reviewer = roles
    request = bridge._WorkflowStart.model_validate_json(_request(direct).read())
    retry = None
    if recover:
        native = tester.side_effect
        tester.side_effect = PilotNativeRunError("模拟角色失联")
        assert _call(direct)["status"] == "unknown"
        tester.side_effect = native
        previous = read_pilot_state(direct).test
        assert previous and previous.state == "claimed"
        retry = PilotTestRetry(
            blocked_call_id=previous.run.call_id,
            execution_stopped=True,
            recovery_verified=True,
            recover_interrupted=True,
        )
    retry_payload = retry.model_dump() if retry else None
    captured: list[Context] = []

    def interrupt(*_: object) -> None:
        assert get_config()["metadata"]["langgraph_node"] == "tester"
        captured.append(copy_context())
        raise RuntimeError("模拟认领前宿主中断")

    with monkeypatch.context() as patch:
        patch.setattr(pilot_tester, "_require_test_launch", interrupt)
        _call(direct, exit_code=1, test_retry=retry_payload)
    (stale,) = captured
    before = read_pilot_state(direct)

    def deny_replay() -> bool:
        with pytest.raises(TaskConflictError, match="验收图"):
            if retry:
                stale.run(
                    pilot_tester.claim_pilot_test_retry,
                    developer_run=direct,
                    checks=request.checks,
                    retry=retry,
                    authorized=True,
                    role_available=True,
                )
            else:
                stale.run(
                    entry.claim_pilot_tester,
                    developer_run=direct,
                    check_ids=("fixed",),
                    checks=request.checks,
                    authorized=True,
                    role_available=True,
                )
        assert read_pilot_state(direct) == before
        return True

    deny_replay()
    probe.side_effect = deny_replay
    assert _call(direct, test_retry=retry_payload)["status"] == "review_passed"
    assert tester.call_count == 1 + int(recover)
    assert probe.call_count == 2 + int(recover)
    reviewer.assert_called_once()


def test_graph_rejects_repair_drift_without_binding_preflight(
    developer_project: Path,
    ready: PilotDeveloperRun,
    roles: tuple[Mock, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, tester, reviewer = roles
    with monkeypatch.context() as failure:
        _fake_tester(failure, developer_project, fails=True)
        failure.setattr(bridge._Host, "diagnose", Mock(return_value=None))
        assert _call(ready)["status"] == "needs_diagnosis"
        failed = entry.find_pilot_tester_run(task_id=ready.task_id)
        assert failed and failed.state == "failed"
        failure.setattr(entry, "_invoke_pilot", Mock(return_value=_REPAIR))
        assert _review(failed.run) == _REPAIR
        repair = _claim_repair(failed.run)

    _publish_repair(developer_project, repair, "signed repair")
    signed = read_pilot_state(repair)
    assert signed.repair_round == 1 and signed.recovery is None
    changed = developer_project / _PATH
    changed.write_text("drift after ready", encoding="utf-8")
    _call(repair, exit_code=1)
    tester.assert_not_called()
    reviewer.assert_not_called()

    changed.write_text("signed repair", encoding="utf-8")
    assert read_pilot_state(repair) == signed
    result = _call(repair)
    assert result["status"] == "review_passed" and _call(repair) == result
    assert result["test_run"]["candidate_tree"] == signed.candidate_tree
    tester.assert_called_once()
    reviewer.assert_called_once()


def test_graph_revalidates_preflight_after_exit_before_claim(
    ready: PilotDeveloperRun, roles: tuple[Mock, Mock, Mock], monkeypatch: pytest.MonkeyPatch
) -> None:
    probe, tester, reviewer = roles
    with monkeypatch.context() as interrupted:
        claim = Mock(side_effect=RuntimeError("模拟预检通过后中断"))
        interrupted.setattr(entry, "claim_pilot_tester", claim)
        _call(ready, exit_code=1)
        claim.assert_called_once()
    saved = read_pilot_state(ready)
    assert saved.phase == "preflight" and saved.recovery == "recheck_before_claim"
    assert saved.test is None and saved.check_manifest and saved.budget_digest
    _call(ready, exit_code=1, authorized=False)
    changed = json.loads(_request(ready).read())["checks"]
    changed[0]["timeout_seconds"] = 180
    _call(ready, exit_code=1, checks=changed)
    assert read_pilot_state(ready) == saved
    probe.return_value = False
    assert _call(ready)["status"] == "preflight_blocked"
    _call(ready, exit_code=1, checks=changed)
    assert read_pilot_state(ready).budget_digest == saved.budget_digest
    tester.assert_not_called()
    reviewer.assert_not_called()
    probe.return_value = True
    assert _call(ready)["status"] == "review_passed"
    final = read_pilot_state(ready)
    assert final.phase == "delivery" and final.reason is None
    assert final.candidate_tree == saved.candidate_tree
    assert (
        final.check_manifest == saved.check_manifest and final.budget_digest == saved.budget_digest
    )
    assert probe.call_count == 3
    tester.assert_called_once()
    reviewer.assert_called_once()


def test_graph_interrupted_check_requires_explicit_recovery(
    ready: PilotDeveloperRun, roles: tuple[Mock, Mock, Mock], monkeypatch: pytest.MonkeyPatch
) -> None:
    probe, tester, reviewer = roles
    native = tester.side_effect

    def lose_receipt(*args: object, **kwargs: object) -> None:
        native(*args, **kwargs)
        raise PilotNativeRunError("模拟检查已完成但回执丢失")

    tester.side_effect = lose_receipt
    pending = _call(ready)
    assert pending["status"] == "unknown" and pending["check_progress"][0]["outcome"] == "passed"
    assert _call(ready) == pending
    original = read_pilot_state(ready)
    assert original.test and original.test.state == "started" and original.test.results is None
    retry = dict(
        blocked_call_id=original.test.run.call_id,
        execution_stopped=True,
        recovery_verified=True,
        recover_interrupted=True,
    )
    _call(ready, exit_code=1, test_retry=retry | {"execution_stopped": False})
    assert read_pilot_state(ready) == original
    probe.assert_called_once()
    tester.assert_called_once()
    reviewer.assert_not_called()

    tester.side_effect = native
    repeated = Mock(side_effect=AssertionError("不应重做已保存的检查"))
    monkeypatch.setitem(checks._PYTHON, "pytest", repeated)
    result = _call(ready, test_retry=retry)
    assert result["status"] == "review_passed"
    final = read_pilot_state(ready)
    assert final.test and final.test.state == "passed" and final.test.results == original.progress
    assert final.retry_of == original.test.run.call_id and final.test.run != original.test.run
    archived = read_pilot_test_retry(final.test.run)
    assert archived and archived[0].run == original.test.run
    assert archived[0].state == "started" and archived[0].results == original.progress
    assert probe.call_count == tester.call_count == 2
    repeated.assert_not_called()
    reviewer.assert_called_once()


def test_graph_failed_codex_candidate_cannot_launch_workbench_repair(
    developer_project: Path,
    direct: PilotDeveloperRun,
    roles: tuple[Mock, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe, _, reviewer = roles
    tester = _fake_tester(monkeypatch, developer_project, fails=True)
    result = _call(direct, developer_available=False)
    assert result["status"] == "failed" and result["review"] is None
    assert _call(direct, developer_available=False) == result
    state = read_pilot_state(direct)
    assert state.is_direct and state.phase == "repair" and state.reason == "test_failed"
    assert state.repair_round == 0
    probe.assert_called_once()
    tester.assert_called_once()
    reviewer.assert_not_called()


def test_graph_resumes_between_test_and_review(
    ready: PilotDeveloperRun,
    roles: tuple[Mock, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    probe, tester, reviewer = roles
    with monkeypatch.context() as interrupted:
        claim = Mock(side_effect=RuntimeError("模拟审查认领前中断"))
        interrupted.setattr(pilot_workflow, "claim_pilot_review", claim)
        _call(ready, exit_code=1)
        claim.assert_called_once()
    state = read_pilot_state(ready)
    assert state.phase == "review" and state.test and state.test.state == "passed"
    assert state.review is None
    changed = json.loads(_request(ready).read())["checks"]
    changed[0]["timeout_seconds"] = 180
    _call(ready, exit_code=1, checks=changed)
    assert read_pilot_state(ready) == state
    with monkeypatch.context() as disabled:
        settings = get_development_settings().model_copy(update={"enabled": False})
        disabled.setattr("backend.config._development", settings)
        _call(ready, exit_code=1)
        with pytest.raises(PermissionError, match="未认领"):
            bridge.serve_pilot_quality(_request(ready), StringIO(), pilot_workflow=True)
    assert (tmp_path / "llm.jsonl").read_text("utf8").count("pilot.audit.disabled") == 2
    assert read_pilot_state(ready) == state
    reviewer.assert_not_called()
    result = _call(ready)
    assert result["status"] == "review_passed"
    assert result["test_run"]["call_id"] == state.test.run.call_id
    probe.assert_called_once()
    tester.assert_called_once()
    reviewer.assert_called_once()


def test_graph_review_retry_stays_bound_to_test(
    ready: PilotDeveloperRun, roles: tuple[Mock, Mock, Mock], monkeypatch: pytest.MonkeyPatch
) -> None:
    probe, tester, reviewer = roles
    native = reviewer.side_effect

    def block(
        _task_id: str, *, run: PilotReviewRun, on_started: Callable[[], None], **_: object
    ) -> str:
        on_started()
        return json.dumps(run.model_dump() | {"status": "blocked", "summary": "output_truncated"})

    reviewer.side_effect = block
    result = _call(ready)
    assert result["status"] == "review_blocked" and _call(ready) == result
    state = read_pilot_state(ready)
    assert state.review and state.reason == "output_truncated"
    retry = _retry_request(state.review.run)
    _call(ready, exit_code=1, review_retry=retry | {"test_call_id": "b" * 32})
    with monkeypatch.context() as disabled:
        settings = get_development_settings().model_copy(update={"enabled": False})
        disabled.setattr("backend.config._development", settings)
        _call(ready, exit_code=1, review_retry=retry)
        assert _call(ready) == result
    assert read_pilot_state(ready) == state
    reviewer.assert_called_once()
    reviewer.side_effect = native
    final = _call(ready, review_retry=retry)
    assert final["status"] == "review_passed"
    assert final["review"]["retry_of"] == state.review.run.call_id
    assert final["test_run"] == result["test_run"]
    assert reviewer.call_count == 2
    probe.assert_called_once()
    tester.assert_called_once()
