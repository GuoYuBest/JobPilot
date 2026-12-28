"""从 Pilot 命令验证同号预检、独测和只读审查。"""

import json
import sys
from collections.abc import Callable
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from subprocess import TimeoutExpired
from typing import Any
from unittest.mock import Mock

import pytest
from test_pilot_developer import _PATH, _complete, _git, _ready_test_worktree, _test_report
from test_pilot_developer import developer_project as developer_project

from workbench.agents.pilot_tester import PilotTestResult
from workbench.workflow import entry, pilot_workflow
from workbench.workflow import pilot_quality_bridge as bridge
from workbench.workflow import pilot_test_checks as checks
from workbench.workflow.pilot_developer import PilotDeveloperRun
from workbench.workflow.pilot_review import PilotReviewRun, find_pilot_review
from workbench.workflow.pilot_tester import PilotTesterRun
from workbench.workflow.task_store import TaskConflictError

_TARGET = "tests/test_example.py"
_SCOPE = "核对已获批准的说明文件改动及其验收条件"


@pytest.fixture
def ready(developer_project: Path) -> PilotDeveloperRun:
    (developer_project / ".git/info/exclude").write_text("/output/tests/*\n", encoding="utf-8")
    return _ready_test_worktree(developer_project)


def _request(run: PilotDeveloperRun, **updates: object) -> StringIO:
    return StringIO(
        json.dumps(
            {
                "developer_run": run.model_dump(mode="json"),
                "checks": [{"check_id": "fixed", "operation": "pytest", "targets": [_TARGET]}],
                "authorized": True,
                "tester_available": True,
                "developer_available": True,
                "review_scope": _SCOPE,
            }
            | updates
        )
        + "\n"
    )


def _call(run: PilotDeveloperRun) -> dict[str, Any]:
    stdout = StringIO()
    bridge.serve_pilot_quality(_request(run), stdout, pilot_workflow=True)
    result: dict[str, Any] = json.loads(stdout.getvalue())
    assert result["event"] == "finished"
    return result


def _fake_tester(
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
    *,
    exercise_mailbox: bool = True,
    drift: bool = False,
) -> Mock:
    def fixed_check(project_root: Path, targets: list[str]) -> str:
        assert project_root == root
        assert targets == [_TARGET]
        return f"{_TARGET}: 1 passed"

    def native(
        task_id: str,
        *,
        stage: str,
        run: PilotTesterRun,
        authorized: bool,
        message: str,
        on_started: Callable[[], None],
    ) -> str:
        assert stage == "tester" and authorized is True and task_id == run.task_id
        (mailbox,) = (root / "output/tests").glob("pilot-sandbox-*")
        assert mailbox.name in message and run.check_ids == ("fixed",)
        assert find_pilot_review(task_id) is None
        on_started()
        if exercise_mailbox:
            output = StringIO()
            with redirect_stdout(output):
                assert checks.main((mailbox.name, "fixed")) == 0
            assert output.getvalue() == "passed\n"
        if drift:
            (root / _PATH).write_text("changed after the fixed check", encoding="utf-8")
        return _test_report(run, results=[{"check_id": "fixed", "outcome": "passed"}])

    monkeypatch.setitem(checks._PYTHON, "pytest", fixed_check)
    runner = Mock(side_effect=native)
    monkeypatch.setattr(bridge, "run_pilot_native_role", runner)
    return runner


def test_pilot_cli_blocks_before_claim_when_preflight_cannot_start(
    ready: PilotDeveloperRun,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    preflight, tester, reviewer = Mock(return_value=False), Mock(), Mock()
    monkeypatch.setattr(pilot_workflow, "preflight_pilot_tester", preflight)
    monkeypatch.setattr(bridge, "run_pilot_native_role", tester)
    monkeypatch.setattr(pilot_workflow, "run_pilot_native_role", reviewer)
    monkeypatch.setattr(sys, "stdin", _request(ready))

    assert bridge.main(["--pilot-workflow"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "event": "finished",
        "status": "preflight_blocked",
        "developer_run": ready.model_dump(),
        "test_run": None,
        "review": None,
    }
    assert entry.find_pilot_tester_run(task_id=ready.task_id) is None
    assert find_pilot_review(ready.task_id) is None
    preflight.assert_called_once_with()
    tester.assert_not_called()
    reviewer.assert_not_called()
    events = [json.loads(line) for line in (tmp_path / "llm.jsonl").read_text("utf-8").splitlines()]
    assert events[-1]["event"] == "pilot.workflow.preflight.blocked"
    assert events[-1]["level"] == "WARNING"
    assert events[-1]["request_id"] == ready.task_id
    assert not any(event["event"] == "pilot.tester.claimed" for event in events)


@pytest.mark.parametrize("updates", [{"authorized": False}, {"review_scope": "  "}])
def test_pilot_cli_requires_authorization_and_original_review_scope(
    ready: PilotDeveloperRun,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    updates: dict[str, object],
) -> None:
    preflight, tester, reviewer = Mock(), Mock(), Mock()
    monkeypatch.setattr(pilot_workflow, "preflight_pilot_tester", preflight)
    monkeypatch.setattr(bridge, "run_pilot_native_role", tester)
    monkeypatch.setattr(pilot_workflow, "run_pilot_native_role", reviewer)
    monkeypatch.setattr(sys, "stdin", _request(ready, **updates))

    assert bridge.main(["--pilot-workflow"]) == 1
    assert not capsys.readouterr().out
    assert entry.find_pilot_tester_run(task_id=ready.task_id) is None
    assert find_pilot_review(ready.task_id) is None
    preflight.assert_not_called()
    tester.assert_not_called()
    reviewer.assert_not_called()


@pytest.mark.parametrize("review_result", ["passed", "timeout", "foreign_report", "defects"])
def test_pilot_dispatches_review_after_durable_test_and_never_redelivers(
    developer_project: Path,
    ready: PilotDeveloperRun,
    monkeypatch: pytest.MonkeyPatch,
    review_result: str,
) -> None:
    def preflight() -> bool:
        assert entry.find_pilot_tester_run(task_id=ready.task_id) is None
        return True

    def review(
        task_id: str,
        *,
        stage: str,
        run: PilotReviewRun,
        authorized: bool,
        message: str,
        on_started: Callable[[], None],
    ) -> str:
        assert (
            stage == "reviewer" and authorized is True and task_id == ready.task_id == run.task_id
        )
        assert _SCOPE in message and "fixed" in message
        persisted = entry.find_pilot_tester_run(task_id=task_id)
        assert persisted is not None and persisted.state == "passed"
        assert persisted.results == (PilotTestResult(check_id="fixed", outcome="passed"),)
        assert persisted.run.call_id == run.test_call_id
        assert persisted.run.developer_call_id == run.developer_call_id == ready.call_id
        assert persisted.run.candidate_tree == run.candidate_tree
        claimed = find_pilot_review(task_id)
        assert claimed is not None and claimed.run == run and claimed.state == "claimed"
        on_started()
        if review_result == "timeout":
            raise TimeoutExpired("opaque-review-command", 1)
        report = run.model_dump(mode="json") | {
            "status": "defects" if review_result == "defects" else "passed",
            "summary": "模拟只读审查回执",
        }
        if review_result == "foreign_report":
            report["call_id"] = "f" * 32
        return json.dumps(report)

    before_test, run_review = Mock(side_effect=preflight), Mock(side_effect=review)
    monkeypatch.setattr(pilot_workflow, "preflight_pilot_tester", before_test)
    monkeypatch.setattr(pilot_workflow, "run_pilot_native_role", run_review)
    run_test = _fake_tester(monkeypatch, developer_project)

    result = _call(ready)
    persisted = find_pilot_review(ready.task_id)
    assert persisted is not None
    assert result["review"] == persisted.model_dump(mode="json")
    expected_states = {
        "passed": ("passed", "review_passed"),
        "timeout": ("started", "review_unknown"),
        "foreign_report": ("started", "review_unknown"),
        "defects": ("defects", "review_defects"),
    }
    assert (persisted.state, result["status"]) == expected_states[review_result]
    assert _call(ready) == result
    before_test.assert_called_once_with()
    run_test.assert_called_once()
    run_review.assert_called_once()

    _git(developer_project, "add", "--", _PATH)
    _git(developer_project, "commit", "-m", "tested fixture")
    commit = _git(developer_project, "rev-parse", "HEAD")
    assert _git(developer_project, "rev-parse", "HEAD^{tree}") == persisted.run.candidate_tree
    if review_result == "passed":
        _complete(ready, commit)
    else:
        with pytest.raises(TaskConflictError, match="独立只读审查通过回执"):
            _complete(ready, commit)


@pytest.mark.parametrize("failure", ["missing_evidence", "candidate_drift"])
def test_pilot_does_not_review_unverified_or_changed_candidate(
    developer_project: Path,
    ready: PilotDeveloperRun,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
) -> None:
    before_test, reviewer = Mock(return_value=True), Mock()
    monkeypatch.setattr(pilot_workflow, "preflight_pilot_tester", before_test)
    monkeypatch.setattr(pilot_workflow, "run_pilot_native_role", reviewer)
    tester = _fake_tester(
        monkeypatch,
        developer_project,
        exercise_mailbox=failure == "candidate_drift",
        drift=failure == "candidate_drift",
    )
    monkeypatch.setattr(sys, "stdin", _request(ready))

    assert bridge.main(["--pilot-workflow"]) == 1
    capture = capsys.readouterr()
    assert not capture.out and "请按原任务查询当前状态" in capture.err
    persisted = entry.find_pilot_tester_run(task_id=ready.task_id)
    assert persisted is not None and persisted.state == "started" and persisted.results is None
    assert find_pilot_review(ready.task_id) is None
    assert _call(ready)["status"] == "unknown"
    tester.assert_called_once()
    before_test.assert_called_once_with()
    reviewer.assert_not_called()
