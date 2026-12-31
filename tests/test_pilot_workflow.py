"""从 Pilot 命令验证同号预检、独测和只读审查。"""

import json
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from dataclasses import asdict, replace
from io import StringIO
from pathlib import Path
from subprocess import TimeoutExpired
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
import test_pilot_test_retry as retry
from langgraph.config import get_config
from test_pilot_developer import (
    _PATH,
    _complete,
    _git,
    _ready_test_worktree,
    _receipt,
    _test_report,
)
from test_pilot_developer import developer_project as developer_project
from test_pilot_repair import _REPAIR, _STOP

from backend.config import get_development_settings
from workbench.agents.pilot_tester import PilotTestResult
from workbench.tools.check_tools import DEFAULT_PYTHON_CHECK_TIMEOUT_SECONDS
from workbench.tools.tool_scope import ToolError
from workbench.workflow import entry, pilot_native_run, pilot_workflow
from workbench.workflow import pilot_quality_bridge as bridge
from workbench.workflow import pilot_test_checks as checks
from workbench.workflow.intent.task_state import UnconfirmedResultError
from workbench.workflow.pilot_developer import PilotDeveloperRun
from workbench.workflow.pilot_native_run import PilotNativeRunError, PilotReviewEvidence
from workbench.workflow.pilot_quality import PilotDefect
from workbench.workflow.pilot_review import (
    PilotReviewRetry,
    PilotReviewRun,
    claim_pilot_review,
    find_pilot_review,
    record_pilot_review_started,
)
from workbench.workflow.pilot_tester import PilotTesterRun, PilotTesterSnapshot
from workbench.workflow.task_store import TaskConflictError, lock_task_store

_TARGET = "tests/test_example.py"
_SCOPE = "核对已获批准的说明文件改动及其验收条件"


def test_compact_review_checks_every_change(monkeypatch: pytest.MonkeyPatch) -> None:
    native = pilot_native_run
    full = b"diff --git a/a b/a\n@@ -1,3 +1,3 @@\n context\n end\n---old\n+++new\n"
    short = full.replace(b" context\n", b"").replace(b"1,3", b"2,2")
    monkeypatch.setattr(native, "_MAX_REVIEW_BYTES", len(short))
    context: dict[str, Any] = {}
    read = Mock()
    monkeypatch.setattr(native, "_git_commit", read)

    def load(original: bytes, reduced: bytes, code: int = 0) -> str | None:
        context.clear()
        read.side_effect = [
            subprocess.CompletedProcess([], 0, original, b""),
            subprocess.CompletedProcess([], code, reduced, b""),
        ]
        return native._complete_review_patch("a" * 40, "b" * 40, context)

    assert load(full, short) == short.decode()
    command = context["immutable_diff_command"]
    assert " -U1 " in command and "-U1" in read.call_args.args
    plan = native._review_segments(command, short.decode())
    assert plan and " -U1 " in plan.command_template
    assert "".join(plan.commands.values()) == short.decode()
    for bad in (full, short.replace(b"old", b"bad"), short.replace(b"a/a", b"a/b"), short[:-7]):
        assert load(full, bad) is None and not context
    assert load(full, short, 1) is None and not context
    assert load(full + b"\xff", short) is None and not context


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


def _call(run: PilotDeveloperRun, **updates: object) -> dict[str, Any]:
    stdout = StringIO()
    bridge.serve_pilot_quality(_request(run, **updates), stdout, pilot_workflow=True)
    result: dict[str, Any] = json.loads(stdout.getvalue())
    assert result["event"] == "finished"
    return result


def _retry_request(run: PilotReviewRun) -> dict[str, object]:
    return {
        "blocked_call_id": run.call_id,
        "test_call_id": run.test_call_id,
        "candidate_tree": run.candidate_tree,
        "reason": "output_truncated",
        "recovery_step": "output_budget_raised",
        "execution_stopped": True,
        "recovery_verified": True,
        "output_token_budget": 83_217,
    }


@pytest.mark.parametrize("outcome", ["passed", "blocked", "unknown", "candidate_drift"])
def test_pilot_automatically_reuses_formal_review_only_with_live_evidence(
    developer_project: Path,
    ready: PilotDeveloperRun,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    calls: list[PilotReviewRun] = []

    def review(
        _task_id: str,
        *,
        run: PilotReviewRun,
        on_started: Callable[[], None],
        on_truncated_review: Callable[[PilotReviewEvidence], None] | None,
        review_recovery: PilotReviewEvidence | None,
        **_: object,
    ) -> str:
        calls.append(run)
        on_started()
        if review_recovery is None:
            if outcome == "unknown":
                raise PilotNativeRunError("无法核实角色结束")
            assert on_truncated_review is not None
            on_truncated_review(PilotReviewEvidence(run, "diff --git a/a b/a\n+candidate\n"))
            status, summary = "blocked", "output_truncated"
        else:
            assert review_recovery.run == calls[0]
            assert on_truncated_review is None
            status, summary = (
                ("passed", "已核对完整证据")
                if outcome == "passed"
                else ("blocked", "output_truncated")
            )
        return json.dumps(run.model_dump() | {"status": status, "summary": summary})

    reviewer = Mock(side_effect=review)
    if outcome == "candidate_drift":

        def drift(*args: Any, **kwargs: Any) -> Any:
            if kwargs.get("is_automatic"):
                (developer_project / _PATH).write_text("drift", encoding="utf-8")
            return claim_pilot_review(*args, **kwargs)

        monkeypatch.setattr(pilot_workflow, "claim_pilot_review", drift)
    monkeypatch.setattr(pilot_workflow, "preflight_pilot_tester", lambda: True)
    monkeypatch.setattr(pilot_workflow, "run_pilot_native_role", reviewer)
    tester = _fake_tester(monkeypatch, developer_project)

    result = _call(ready)
    expected = (
        "review_unknown"
        if outcome == "unknown"
        else ("review_passed" if outcome == "passed" else "review_blocked")
    )
    assert result["status"] == expected
    tester.assert_called_once()
    if outcome != "candidate_drift":
        assert _call(ready) == result
    if outcome in ("unknown", "candidate_drift"):
        assert len(calls) == 1
        return
    initial, retried = calls
    assert initial == retried.model_copy(update={"call_id": initial.call_id})
    assert result["review"]["retry_of"] == initial.call_id
    old = find_pilot_review(ready.task_id, call_id=initial.call_id)
    assert old is not None and old.state == "blocked" and old.block_reason == "output_truncated"


def _fake_tester(
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
    *,
    exercise_mailbox: bool = True,
    drift: bool = False,
    prior_review: PilotReviewRun | None = None,
    fails: bool = False,
) -> Mock:
    outcome = "failed" if fails else "passed"

    def fixed_check(project_root: Path, targets: list[str]) -> str:
        assert project_root == root
        assert targets == [_TARGET]
        if fails:
            raise ToolError("check_failed", "1 failed", 1)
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
        audit = find_pilot_review(task_id)
        assert (audit.run if audit else None) == prior_review
        on_started()
        if exercise_mailbox:
            output = StringIO()
            with redirect_stdout(output):
                assert checks.main((mailbox.name, "fixed")) == 0
            assert output.getvalue() == f"{outcome}\n"
        if drift:
            (root / _PATH).write_text("changed after the fixed check", encoding="utf-8")
        return _test_report(
            run, status=outcome, results=[{"check_id": "fixed", "outcome": outcome}]
        )

    monkeypatch.setitem(checks._PYTHON, "pytest", fixed_check)
    runner = Mock(side_effect=native)
    monkeypatch.setattr(bridge, "run_pilot_native_role", runner)
    return runner


@pytest.mark.parametrize(
    ("phase", "reason"),
    [
        ("initial", "environment"),
        ("initial", "disabled"),
        ("retry", "disabled"),
        ("initial", "timeout"),
        ("initial", "stream"),
        ("retry", "timeout"),
        ("retry", "stream"),
        ("retry", "evidence"),
        ("retry", "tool"),
    ],
)
def test_pilot_cli_blocks_before_claim_when_preflight_cannot_start(
    developer_project: Path,
    ready: PilotDeveloperRun,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    phase: str,
    reason: str,
) -> None:
    options: dict[str, object] = {}
    if phase == "retry":
        passed = replace(retry._CHECKS[0], before_tester_claim=True)
        blocked = entry.claim_pilot_tester(
            developer_run=ready,
            check_ids=(passed.check_id, retry._TIMEOUT.check_id),
            authorized=True,
            role_available=True,
            checks=(passed, retry._CHECKS[-1]),
        )
        entry.record_pilot_tester_stage(run=blocked, status="started")
        retry._record(blocked, (retry._PASSED[0], retry._TIMEOUT))
        options.update(
            checks=[asdict(passed), asdict(retry._RETRY_CHECKS[-1])],
            test_retry={
                "blocked_call_id": blocked.call_id,
                "execution_stopped": True,
                "recovery_verified": True,
            },
        )
    before = entry.find_pilot_tester_run(task_id=ready.task_id)
    tester, reviewer = Mock(), Mock()
    probe = Mock(return_value=subprocess.CompletedProcess([], 0, b"unexpected"))
    probe.side_effect = {
        "timeout": TimeoutExpired("fixture", 20),
        "stream": BrokenPipeError(),
        "tool": FileNotFoundError(),
    }.get(reason)
    preflight = Mock(wraps=pilot_native_run.probe_pilot_tester)
    if reason == "environment":
        preflight.return_value = False
    if reason == "disabled":
        settings = get_development_settings().model_copy(update={"enabled": False})
        monkeypatch.setattr("backend.config._development", settings)
    monkeypatch.setattr(pilot_workflow, "preflight_pilot_tester", preflight)
    monkeypatch.setattr(pilot_native_run, "_ROOT", developer_project)
    monkeypatch.setattr(pilot_native_run, "resolve_codex_cli", lambda _: "fake-codex")
    monkeypatch.setattr(pilot_native_run, "build_child_environment", lambda: {})
    process = SimpleNamespace(**vars(subprocess))
    process.run = probe
    monkeypatch.setattr(pilot_native_run, "subprocess", process)
    early = Mock()
    monkeypatch.setattr("workbench.workflow.pilot_quality._execute_check", early)
    monkeypatch.setattr(bridge, "run_pilot_native_role", tester)
    monkeypatch.setattr(pilot_workflow, "run_pilot_native_role", reviewer)
    monkeypatch.setattr(sys, "stdin", _request(ready, **options))

    assert bridge.main(["--pilot-workflow"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "event": "finished",
        "status": "preflight_blocked",
        "developer_run": ready.model_dump(),
        "test_run": None,
        "review": None,
    }
    if reason == "disabled":
        # 验收映射缺失早于探针，也必须能记录受阻，不能消耗续测。
        bad = json.loads(_request(ready, **options).getvalue())["checks"]
        bad[0]["acceptance"] = ["不属于本次规划"]
        rejected = _call(ready, test_retry=options.get("test_retry"), checks=bad)
        assert rejected["status"] == "preflight_blocked"
    assert entry.find_pilot_tester_run(task_id=ready.task_id) == before
    assert find_pilot_review(ready.task_id) is None
    preflight.assert_called_once_with()
    assert probe.call_count == int(reason not in ("disabled", "environment"))
    early.assert_not_called()
    tester.assert_not_called()
    reviewer.assert_not_called()
    events = [json.loads(line) for line in (tmp_path / "llm.jsonl").read_text("utf-8").splitlines()]
    if reason == "disabled":
        assert events.pop()["event"] == f"pilot.preflight.{phase}.coverage.blocked"
        reason = "environment"
    assert events[-1]["event"] == f"pilot.preflight.{phase}.{reason}.blocked"
    assert events[-1]["level"] == "WARNING"
    assert events[-1]["request_id"] == ready.task_id
    assert not any(event["event"] == "pilot.tester.retry_claimed" for event in events)
    assert sum(event["event"] == "pilot.tester.claimed" for event in events) == int(
        phase == "retry"
    )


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
        **_: object,
    ) -> str:
        assert (
            stage == "reviewer" and authorized is True and task_id == ready.task_id == run.task_id
        )
        assert _SCOPE in message and "fixed" in message
        persisted = entry.find_pilot_tester_run(task_id=task_id)
        assert persisted is not None and persisted.state == "passed"
        assert persisted.results == (
            PilotTestResult(
                check_id="fixed",
                outcome="passed",
                timeout_seconds=DEFAULT_PYTHON_CHECK_TIMEOUT_SECONDS,
            ),
        )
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
    with pytest.raises(TaskConflictError):
        _call(ready, review_retry=_retry_request(persisted.run))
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


@pytest.mark.parametrize("retry_status", ["passed", "blocked"])
def test_pilot_cli_retries_same_candidate_after_confirmed_review_block(
    developer_project: Path,
    ready: PilotDeveloperRun,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    retry_status: str,
) -> None:
    reviews: list[PilotReviewRun] = []

    def review(run: PilotReviewRun, on_started: Callable[[], None], **_: object) -> str:
        reviews.append(run)
        on_started()
        if len(reviews) == 1:
            outcome = {"status": "blocked", "summary": "output_truncated"}
        elif retry_status == "blocked":
            outcome = {"status": "blocked", "summary": "tool_unavailable"}
        else:
            outcome = {"status": "passed", "summary": "已核对完整证据"}
        return json.dumps(run.model_dump() | outcome)

    launch = Mock(side_effect=lambda _task, **kwargs: review(**kwargs))
    monkeypatch.setattr(pilot_workflow, "preflight_pilot_tester", lambda: True)
    monkeypatch.setattr(pilot_workflow, "run_pilot_native_role", launch)
    tester = _fake_tester(monkeypatch, developer_project)

    blocked = _call(ready)
    assert blocked["status"] == "review_blocked"
    assert blocked["review"]["block_reason"] == "output_truncated"
    assert _call(ready) == blocked
    previous = reviews[0]
    retry = _retry_request(previous)
    with pytest.raises(ValueError):
        _call(ready, review_retry=retry | {"recovery_verified": False})
    without_budget = {key: value for key, value in retry.items() if key != "output_token_budget"}
    with pytest.raises(ValueError):
        _call(ready, review_retry=without_budget)
    for invalid_budget in (None, True, "83217", 83217.0, 0, -1, 100_001):
        with pytest.raises(ValueError):
            _call(ready, review_retry=retry | {"output_token_budget": invalid_budget})
    for reason, action in (
        ("tool_unavailable", "tool_restored"),
        ("evidence_unavailable", "evidence_restored"),
    ):
        other_recovery = without_budget | {"reason": reason, "recovery_step": action}
        assert PilotReviewRetry.model_validate(other_recovery).output_token_budget is None
        for unwanted_budget in (83_217, None):
            with pytest.raises(ValueError):
                _call(ready, review_retry=other_recovery | {"output_token_budget": unwanted_budget})
    for changes in (
        {"blocked_call_id": "b" * 32},
        {"candidate_tree": "c" * 40},
        {"test_call_id": "d" * 32},
    ):
        with pytest.raises(TaskConflictError):
            _call(ready, review_retry=retry | changes)
    with pytest.raises(TaskConflictError):
        _call(
            ready,
            review_retry=without_budget
            | {"reason": "tool_unavailable", "recovery_step": "tool_restored"},
        )
    with monkeypatch.context() as foreign_host:
        foreign_host.setenv("CODEX_THREAD_ID", "1" * 32)
        with pytest.raises(PermissionError):
            _call(ready, review_retry=retry)
    changed_file = developer_project / _PATH
    original = changed_file.read_bytes()
    changed_file.write_bytes(original + b"\ncandidate drift\n")
    with pytest.raises(TaskConflictError):
        _call(ready, review_retry=retry)
    changed_file.write_bytes(original)
    launch.assert_called_once()
    completed = _call(ready, review_retry=retry)
    assert completed["status"] == f"review_{retry_status}"
    assert completed["test_run"] == blocked["test_run"]
    assert completed["review"]["retry_of"] == previous.call_id
    assert reviews[1].call_id != previous.call_id
    assert reviews[1] == previous.model_copy(update={"call_id": reviews[1].call_id})
    historical = find_pilot_review(ready.task_id, call_id=previous.call_id)
    assert historical is not None and historical.state == "blocked"
    assert _call(ready, review_retry=retry) == completed
    assert _call(ready) == completed
    tester.assert_called_once()
    assert launch.call_count == 2
    initial_message, retry_message = (call.kwargs["message"] for call in launch.call_args_list)
    assert "max_output_tokens" not in initial_message
    assert "输出预算为 83217" in retry_message
    assert "immutable_diff_command" in retry_message
    assert "工具参数 max_output_tokens，保持 Git 命令原样" in retry_message
    events = [
        json.loads(line)["event"]
        for line in (tmp_path / "llm.jsonl").read_text("utf-8").splitlines()
    ]
    assert [event for event in events if event.startswith("pilot.audit.")] == [
        "pilot.audit.claimed",
        "pilot.audit.started",
        "pilot.audit.blocked",
        "pilot.audit.retry_claimed",
        "pilot.audit.started",
        f"pilot.audit.{retry_status}",
    ]
    _git(developer_project, "add", "--", _PATH)
    _git(developer_project, "commit", "-m", "reviewed fixture")
    commit = _git(developer_project, "rev-parse", "HEAD")
    if retry_status == "passed":
        _complete(ready, commit)
    else:
        assert completed["review"]["block_reason"] == "tool_unavailable"
        with pytest.raises(TaskConflictError, match="独立只读审查通过回执"):
            _complete(ready, commit)


def test_review_retry_migrates_history_and_claims_once(
    developer_project: Path, ready: PilotDeveloperRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    with lock_task_store() as db, db:
        db.execute("""CREATE TABLE pilot_audit_history (
            sequence INTEGER PRIMARY KEY,
            task_id TEXT NOT NULL REFERENCES pilot_developer_runs(task_id),
            developer_call_id TEXT NOT NULL,
            test_call_id TEXT NOT NULL UNIQUE,
            call_id TEXT NOT NULL UNIQUE,
            candidate_tree TEXT NOT NULL,
            state TEXT NOT NULL,
            defect TEXT
        ) STRICT""")
        db.execute("CREATE INDEX pilot_audit_task ON pilot_audit_history(task_id)")
        db.execute(
            "INSERT INTO pilot_audit_history VALUES (7, ?, ?, ?, ?, ?, 'blocked', NULL)",
            (ready.task_id, ready.call_id, "a" * 32, "b" * 32, "c" * 40),
        )
    old = find_pilot_review(ready.task_id, call_id="b" * 32)
    assert old is not None and old.state == "blocked" and old.block_reason is None

    def blocked(run: PilotReviewRun, on_started: Callable[[], None], **_: object) -> str:
        on_started()
        return json.dumps(run.model_dump() | {"status": "blocked", "summary": "output_truncated"})

    monkeypatch.setattr(pilot_workflow, "preflight_pilot_tester", lambda: True)
    monkeypatch.setattr(
        pilot_workflow, "run_pilot_native_role", lambda _task, **kwargs: blocked(**kwargs)
    )
    _fake_tester(monkeypatch, developer_project, prior_review=old.run)
    assert _call(ready)["status"] == "review_blocked"
    assert find_pilot_review(ready.task_id, call_id=old.run.call_id) == old
    with lock_task_store() as db:
        assert db.execute(
            "SELECT sequence FROM pilot_audit_history WHERE call_id=?", (old.run.call_id,)
        ).fetchone() == (7,)
    latest = find_pilot_review(ready.task_id)
    tested = entry.find_pilot_tester_run(task_id=ready.task_id)
    assert latest is not None and tested is not None
    with pytest.raises(TaskConflictError):
        claim_pilot_review(
            tested.run,
            retry=PilotReviewRetry.model_validate(
                _retry_request(latest.run) | {"blocked_call_id": old.run.call_id}
            ),
        )
    retry = PilotReviewRetry.model_validate(_retry_request(latest.run))
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = [
            future.result()
            for future in (
                pool.submit(claim_pilot_review, tested.run, retry=retry),
                pool.submit(claim_pilot_review, tested.run, retry=retry),
            )
        ]
    assert first[0] == second[0] and sorted((first[1], second[1])) == [False, True]
    assert first[0].retry_of == latest.run.call_id
    with pytest.raises(TaskConflictError):
        record_pilot_review_started(latest.run)
    assert claim_pilot_review(tested.run) == (first[0], False)
    # 旧任务已认领技术续审，但当时没有续审材料列。原关联仍可回查，不能再次派发。
    with lock_task_store() as db:
        db.execute("ALTER TABLE pilot_audit_history DROP COLUMN retry_request")
        db.execute("ALTER TABLE pilot_audit_history DROP COLUMN retry_seal")
    assert claim_pilot_review(tested.run, retry=retry) == (first[0], False)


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


@pytest.mark.parametrize(
    ("scenario", "expected_status", "expected_calls"),
    [
        ("passed", "review_passed", (2, 2, 1, 1)),
        ("approval_recovered", "review_passed", (2, 2, 1, 1)),
        ("mixed_budget", "exhausted", (4, 3, 3, 3)),
        ("stop", "stopped", (1, 1, 0, 1)),
        ("pilot_unknown", "unknown", (1, 1, 0, 1)),
        ("repair_unknown", "unknown", (1, 1, 1, 1)),
        ("repair_unstarted", "unknown", (1, 1, 1, 1)),
        ("foreign_path", "review_defects", (1, 1, 0, 0)),
    ],
)
def test_pilot_workflow_repairs_review_defect_via_single_line_cli(
    developer_project: Path,
    ready: PilotDeveloperRun,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    scenario: str,
    expected_status: str,
    expected_calls: tuple[int, int, int, int],
) -> None:
    tester_runs: list[PilotTesterRun] = []
    reviewer_runs: list[PilotReviewRun] = []
    repair_runs: list[PilotDeveloperRun] = []
    summary = "首页缺失导航链接，进入示例页面后无法返回"
    repair_evidence: list[dict[str, str]] = []
    outcomes: tuple[checks.Outcome, ...] = (
        ("passed", "failed", "passed", "passed") if scenario == "mixed_budget" else ("passed",) * 2
    )
    check_outcomes = iter(outcomes)

    def execute(project: Path, check: checks.PilotApprovedCheck) -> PilotTestResult:
        assert project == developer_project
        assert check.targets == (_TARGET,) and check.check_id == "fixed"
        return PilotTestResult(
            check_id=check.check_id,
            outcome=next(check_outcomes),
            timeout_seconds=DEFAULT_PYTHON_CHECK_TIMEOUT_SECONDS,
        )

    def test_or_repair(
        task_id: str,
        *,
        stage: str,
        run: PilotTesterRun | PilotDeveloperRun,
        authorized: bool,
        message: str,
        on_started: Callable[[], None],
    ) -> str:
        assert authorized is True and task_id == run.task_id == ready.task_id
        node = "tester" if isinstance(run, PilotTesterRun) else "repair"
        assert get_config()["metadata"]["langgraph_node"] == node
        if isinstance(run, PilotDeveloperRun) and scenario == "repair_unstarted":
            repair_runs.append(run)
            raise PilotNativeRunError("模拟开发角色尚未确认启动")
        on_started()
        if isinstance(run, PilotTesterRun):
            assert stage == "tester"
            tester_runs.append(run)
            assert run.check_ids == ("fixed",)
            (mailbox,) = (developer_project / "output/tests").glob("pilot-sandbox-*")
            assert mailbox.name in message
            output = StringIO()
            with redirect_stdout(output):
                assert checks.main((mailbox.name, "fixed")) == 0
            outcome = output.getvalue().strip()
            return _test_report(
                run, status=outcome, results=[{"check_id": "fixed", "outcome": outcome}]
            )
        assert stage == "developer"
        assert "禁止" in message or "不得" in message
        repair_runs.append(run)
        repair_evidence.append(json.loads(message.splitlines()[-1]))
        if scenario == "repair_unknown":
            raise PilotNativeRunError("模拟开发角色失联")
        (developer_project / _PATH).write_text(f"修订候选 {len(repair_runs)}", encoding="utf-8")
        return _receipt(run)

    def review(
        task_id: str,
        *,
        stage: str,
        run: PilotReviewRun,
        authorized: bool,
        message: str,
        on_started: Callable[[], None],
        **_: object,
    ) -> str:
        assert (
            authorized is True and task_id == run.task_id == ready.task_id and stage == "reviewer"
        )
        assert "仓库相对路径 | 单行可定位缺陷" in message
        tester = entry.find_pilot_tester_run(task_id=task_id)
        assert tester is not None and tester.state == "passed" and tester.run == tester_runs[-1]
        assert run.test_call_id == tester.run.call_id
        assert run.developer_call_id == tester.run.developer_call_id
        assert run.candidate_tree == tester.run.candidate_tree
        reviewer_runs.append(run)
        on_started()
        if scenario in ("passed", "approval_recovered") and len(reviewer_runs) == 2:
            return json.dumps(run.model_dump() | {"status": "passed", "summary": "修复已核实"})
        path = _TARGET if scenario == "foreign_path" else _PATH
        return json.dumps(
            run.model_dump() | {"status": "defects", "summary": f"{path} | {summary}"}
        )

    diagnosis = Mock(return_value=PilotDefect("fixed", _PATH, "同一固定检查真实失败"))
    if scenario == "mixed_budget":

        def diagnose(_host: bridge._Host, snapshot: PilotTesterSnapshot) -> PilotDefect:
            assert snapshot.state == "failed" and snapshot.run == tester_runs[-1]
            defect: PilotDefect = diagnosis(snapshot)
            return defect

        monkeypatch.setattr(bridge._Host, "diagnose", diagnose)
    else:
        monkeypatch.setattr(
            bridge._Host, "diagnose", Mock(side_effect=AssertionError("审查缺陷不等宿主输入"))
        )

    pilot = Mock(return_value=_STOP if scenario == "stop" else _REPAIR)
    if scenario == "pilot_unknown":
        pilot.side_effect = UnconfirmedResultError("模拟总控失联")
    monkeypatch.setattr(entry, "_invoke_pilot", pilot)
    monkeypatch.setattr(checks, "_execute_check", execute)
    monkeypatch.setattr(pilot_workflow, "preflight_pilot_tester", lambda: True)
    monkeypatch.setattr(bridge, "run_pilot_native_role", test_or_repair)
    monkeypatch.setattr(pilot_workflow, "run_pilot_native_role", review)

    if scenario == "approval_recovered":
        signed_decision = entry.review_pilot_audit_defect

        def lose_decision_response(**kwargs: Any) -> None:
            assert signed_decision(**kwargs).action == "repair"
            raise UnconfirmedResultError("模拟已签收但返回中断")

        monkeypatch.setattr(entry, "review_pilot_audit_defect", lose_decision_response)
        assert _call(ready)["status"] == "unknown"
        assert not repair_runs
        approved = entry.read_pilot_state(ready)
        assert approved.phase == "repair" and approved.reason == "repair_approved"
        assert approved.recovery == "claim_approved_repair" and approved.repair_round == 1

    result = _call(ready)
    assert result["status"] == expected_status
    assert _call(ready) == result
    if scenario in ("stop", "pilot_unknown"):
        decision = entry.read_pilot_state(ready)
        assert decision.phase == "repair" and decision.repair_round == 1
        if scenario == "stop":
            assert decision.reason == "repair_stopped" and decision.recovery is None
        else:
            assert (
                decision.reason == "decision_pending"
                and decision.recovery == "verify_original_call"
            )
    assert (
        len(tester_runs),
        len(reviewer_runs),
        len(repair_runs),
        pilot.call_count,
    ) == expected_calls
    assert {run.task_id for run in tester_runs} == {ready.task_id}
    assert {run.task_id for run in reviewer_runs} == {ready.task_id}
    assert {run.task_id for run in repair_runs} <= {ready.task_id}
    assert len({run.candidate_tree for run in tester_runs}) == len(tester_runs)
    first_review = find_pilot_review(ready.task_id, call_id=reviewer_runs[0].call_id)
    assert first_review is not None and first_review.state == "defects"
    if scenario != "foreign_path":
        assert first_review.defect is not None and first_review.defect.path == _PATH
    else:
        assert first_review.defect is None
    if repair_evidence:
        assert repair_evidence[0] == {"source": "只读审查缺陷", "path": _PATH, "summary": summary}
    if scenario == "mixed_budget":
        diagnosis.assert_called_once()
        assert [issue["source"] for issue in repair_evidence] == [
            "只读审查缺陷",
            "独测失败",
            "只读审查缺陷",
        ]
        history = entry.find_pilot_repair_history(task_id=ready.task_id)
        assert [item.round_number for item in history] == [1, 2, 3]
        assert [item.results[0].outcome for item in history] == ["passed", "failed", "passed"]
    assert summary not in str(result)
    log = (tmp_path / "llm.jsonl").read_text("utf-8")
    assert summary not in log
    events = [json.loads(line)["event"] for line in log.splitlines()]
    assert events.count("pilot.repair.exhausted") == int(scenario == "mixed_budget")
    if scenario == "passed":
        _git(developer_project, "add", "--", _PATH)
        _git(developer_project, "commit", "-m", "tested repair fixture")
        _complete(repair_runs[-1], _git(developer_project, "rev-parse", "HEAD"))
