"""逐项核实同候选的批准检查和只读审查。"""

import json
from collections.abc import Callable
from pathlib import Path
from unittest.mock import Mock

import pytest
import test_pilot_developer as dev
from test_pilot_codex import _accept
from test_pilot_developer import developer_project as developer_project
from test_pilot_test_retry import _CHECKS, _PASSED, _TIMEOUT, _blocked_run, _record, _retry
from test_pilot_workflow import _TARGET, _call, _fake_tester

from workbench.monitor.backend.monitor_events import MonitorEvent
from workbench.workflow import entry, pilot_quality, pilot_quality_bridge, pilot_workflow
from workbench.workflow.pilot_acceptance import _bindings
from workbench.workflow.pilot_developer import PilotDeveloperRun
from workbench.workflow.pilot_review import PilotReviewRun
from workbench.workflow.pilot_test_checks import PilotApprovedCheck, bind_check_plan
from workbench.workflow.task_store import TaskConflictError, lock_task_store

_ITEMS = ("核对正常调用", "核对异常调用")
_CHECK = {
    "check_id": "fixed",
    "operation": "pytest",
    "targets": [_TARGET],
    "acceptance": list(_ITEMS),
}


@pytest.fixture
def items() -> tuple[str, ...]:
    return _ITEMS


@pytest.fixture
def multiple(
    developer_project: Path, monkeypatch: pytest.MonkeyPatch, items: tuple[str, ...]
) -> PilotDeveloperRun:
    (developer_project / ".git/info/exclude").write_text("/output/tests/*\n", encoding="utf-8")
    manager = json.dumps(json.loads(dev._MANAGER) | {"acceptance": items})
    monkeypatch.setattr(dev, "_MANAGER", manager)
    run = dev._claim(
        dev._approve(),
        manager_report=manager,
        handoff=dev._handoff().model_copy(update={"acceptance": items}),
    )
    entry.record_pilot_developer_stage(run=run, status="started")
    (developer_project / dev._PATH).write_text("candidate", encoding="utf-8")
    dev._status(run, "ready")
    return run


@pytest.fixture
def launch(monkeypatch: pytest.MonkeyPatch) -> Mock:
    blocked = Mock(side_effect=AssertionError)
    monkeypatch.setattr(pilot_workflow, "preflight_pilot_tester", blocked)
    monkeypatch.setattr(pilot_workflow, "run_pilot_native_role", blocked)
    monkeypatch.setattr(pilot_quality_bridge, "run_pilot_native_role", blocked)
    return blocked


def test_missing_coverage_stops_before_claim(
    multiple: PilotDeveloperRun, launch: Mock, tmp_path: Path
) -> None:
    cases: tuple[dict[str, object], ...] = (
        {"acceptance": []},
        {"acceptance": [_ITEMS[0]]},
        {"acceptance": [*_ITEMS, "额外要求"]},
        {"acceptance": [*_ITEMS, _ITEMS[1]]},
        {"operation": "frontend_types", "targets": []},
    )
    for update in cases:
        assert _call(multiple, checks=[_CHECK | update])["status"] == "preflight_blocked"
    for native in (True, False):
        with pytest.raises(ValueError, match="每条验收"):
            _accept(multiple, False, native, developer_available=True)
    log = (tmp_path / "llm.jsonl").read_text("utf-8")
    assert log.count("pilot.preflight.initial.coverage.blocked") == len(cases) + 2
    launch.assert_not_called()
    with pytest.raises(ValueError, match="每条验收"):
        entry.claim_pilot_tester(
            developer_run=multiple, check_ids=("fixed",), authorized=True, role_available=True
        )
    assert entry.find_pilot_tester_run(task_id=multiple.task_id) is None


@pytest.mark.parametrize("mode", ["workflow", "native", "stdio"])
@pytest.mark.parametrize("items,partial", [(_ITEMS, False), (_ITEMS, True), (_ITEMS[:1], False)])
def test_retry_missing_coverage(
    multiple: PilotDeveloperRun,
    launch: Mock,
    tmp_path: Path,
    mode: str,
    items: tuple[str, ...],
    partial: bool,
) -> None:
    results = (_PASSED[0], _TIMEOUT) if partial else (_TIMEOUT,)
    ids = tuple(r.check_id for r in results)
    run = entry.claim_pilot_tester(
        developer_run=multiple,
        check_ids=ids,
        checks=tuple(
            PilotApprovedCheck(i, "pytest", (_TARGET,), 90, acceptance=items) for i in ids
        ),
        authorized=True,
        role_available=True,
    )
    entry.record_pilot_tester_stage(run=run, status="started")
    _record(run, results)
    before = entry.find_pilot_tester_run(task_id=run.task_id)
    checks = [_CHECK | dict(check_id=i, timeout_seconds=90) for i in ids]
    checks[-1].update(acceptance=[], timeout_seconds=180)

    def request(call: str) -> str:
        retry = dict(blocked_call_id=call, execution_stopped=True, recovery_verified=True)
        flags = dict(checks=checks, test_retry=retry, developer_available=True)
        return str(_accept(multiple, mode == "workflow", mode == "native", **flags)["status"])

    log = tmp_path / "llm.jsonl"
    event = "pilot.preflight.retry.coverage.blocked"
    with pytest.raises((ValueError, TaskConflictError)):
        request("0" * 32)
    assert event not in log.read_text("utf-8")
    if mode == "workflow":
        assert request(run.call_id) == "preflight_blocked"
    else:
        with pytest.raises(ValueError, match="验收"):
            request(run.call_id)
    assert log.read_text("utf-8").count(event) == 1
    assert entry.find_pilot_tester_run(task_id=run.task_id) == before
    launch.assert_not_called()


def test_approved_mapping_cannot_be_replaced_by_other_approved_check(
    multiple: PilotDeveloperRun,
) -> None:
    checks = tuple(
        PilotApprovedCheck(f"check{i}", "pytest", (_TARGET,), acceptance=(item,))
        for i, item in enumerate(_ITEMS)
    )
    with lock_task_store() as db, db:
        bind_check_plan(
            db, multiple.task_id, (*checks, PilotApprovedCheck("lint", "ruff", (_TARGET,)))
        )
        with pytest.raises(TaskConflictError, match="原批准检查"):
            _bindings(db, multiple.task_id, ("check0", "check1"))
        assert _bindings(db, multiple.task_id) == {"A1": ["check0"], "A2": ["check1"]}
        db.execute(
            "UPDATE pilot_acceptance SET bindings=?",
            (json.dumps({"A1": ["check0"], "A2": ["check0"]}),),
        )
        with pytest.raises(TaskConflictError):
            _bindings(db, multiple.task_id)


def _sql(statement: str, *args: object) -> tuple[str, ...]:
    with lock_task_store() as db, db:
        row: tuple[str, ...] | None = db.execute(statement, args).fetchone()
        return row or ()


@pytest.mark.parametrize("complete", [True, False])
def test_coverage_binds_actual_results_and_review(
    multiple: PilotDeveloperRun,
    developer_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    complete: bool,
) -> None:
    def review(
        task_id: str,
        *,
        run: PilotReviewRun,
        message: str,
        on_started: Callable[[], None],
        **_: object,
    ) -> str:
        assert task_id == multiple.task_id
        assert "A1 核对正常调用 -> fixed" in message and "A2 核对异常调用 -> fixed" in message
        on_started()
        return json.dumps(
            run.model_dump()
            | {
                "status": "passed",
                "summary": "A1,A2 | 两种入口均有对应断言" if complete else "A1 | 正常通过",
            }
        )

    monkeypatch.setattr(pilot_workflow, "preflight_pilot_tester", lambda: True)
    monkeypatch.setattr(pilot_workflow, "run_pilot_native_role", review)
    tester = _fake_tester(monkeypatch, developer_project)
    item = {"checks": {"fixed": "passed"}, "review_passed": False}
    expected = {"A1": item, "A2": item}
    for native in (True, False):
        row = _accept(multiple, False, native, checks=[_CHECK], developer_available=True)
        assert row["status"] == "passed_waiting_review"
        assert row["acceptance"] == expected
    result = _call(multiple, checks=[_CHECK])
    tester.assert_called_once()
    item["review_passed"] = complete
    assert result["acceptance"] == expected
    assert result["status"] == ("review_passed" if complete else "review_blocked")
    with pytest.raises(TaskConflictError):
        _call(multiple, checks=[_CHECK | {"acceptance": list(reversed(_ITEMS))}])
    commit = dev._commit_file(developer_project, dev._PATH, "candidate")
    if not complete:
        with pytest.raises(TaskConflictError):
            dev._complete(multiple, commit)
        return
    original = _sql("DELETE FROM pilot_acceptance RETURNING task_id,criteria,bindings")
    with pytest.raises(TaskConflictError):
        dev._complete(multiple, commit)
    _sql("INSERT INTO pilot_acceptance VALUES(?,?,?,NULL)", *original)
    with pytest.raises(TaskConflictError, match="逐项"):
        dev._complete(multiple, commit)
    _sql("UPDATE pilot_acceptance SET review_call_id=?", result["review"]["run"]["call_id"])
    (passed,) = _sql("SELECT results FROM pilot_tester_runs")
    update = "UPDATE pilot_tester_runs SET results=?"
    for outcome in ("failed", "unverified"):
        duplicate = [{"check_id": "fixed", "outcome": outcome}, *json.loads(passed)]
        _sql(update, json.dumps(duplicate))
        with pytest.raises(TaskConflictError):
            dev._complete(multiple, commit)
    _sql(update, passed)
    dev._complete(multiple, commit)


@pytest.mark.parametrize("seconds", [90, 220, None])
def test_timeout_is_visible_before_retry(
    developer_project: Path, tmp_path: Path, seconds: int | None
) -> None:
    check = (
        PilotApprovedCheck("case4", "frontend_tests")
        if seconds is None
        else PilotApprovedCheck("case4", "pytest", _CHECKS[-1].targets, timeout_seconds=seconds)
    )
    _blocked_run(
        developer_project,
        (*_PASSED, _TIMEOUT.model_copy(update={"timeout_seconds": seconds})),
        checks=(*_CHECKS[:-1], check),
    )
    reason = "timeout" if seconds == 90 else "limit"
    assert f"pilot.tester.{reason}.blocked" in (tmp_path / "llm.jsonl").read_text("utf-8")


def test_blocked_failure_prevents_retry(developer_project: Path, tmp_path: Path) -> None:
    failed = _PASSED[0].model_copy(update={"outcome": "failed"})
    run, test = _blocked_run(developer_project, (failed, *_PASSED[1:], _TIMEOUT))
    with pytest.raises(TaskConflictError, match="已确认失败"):
        _retry(run, test)
    assert "pilot.tester.mixed.timeout.blocked" in (tmp_path / "llm.jsonl").read_text("utf-8")


def test_legacy_delivery_without_gate_tables(developer_project: Path) -> None:
    run = dev._ready_test_worktree(developer_project)
    with lock_task_store() as db, db:
        db.execute("DROP TABLE pilot_tester_runs")
        db.execute("DROP TABLE pilot_acceptance")
        db.execute("ALTER TABLE pilot_developer_runs DROP COLUMN acceptance_digest")
    dev._complete(run, dev._commit_file(developer_project, dev._PATH, "candidate"))


@pytest.mark.parametrize("early", [True, False])
def test_all_block_reasons_reach_monitor(
    developer_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, early: bool
) -> None:
    issues = tuple(
        _TIMEOUT.model_copy(update={"check_id": r.check_id, "reason": "tool_unavailable"})
        for r in _PASSED[:2]
    )
    if early:
        run = dev._ready_test_worktree(developer_project)
        monkeypatch.setattr(pilot_workflow, "preflight_pilot_tester", lambda: True)
        monkeypatch.setattr(
            pilot_quality_bridge, "run_pilot_native_role", Mock(side_effect=AssertionError)
        )
        monkeypatch.setattr(pilot_quality, "_execute_check", Mock(side_effect=[*issues, _TIMEOUT]))
        checks = [
            dict(
                check_id=r.check_id,
                operation="pytest",
                before_tester_claim=True,
                targets=[_TARGET + "::test_one"],
            )
            for r in (*issues, _TIMEOUT)
        ]
        assert _call(run, checks=checks)["status"] == "preflight_blocked"
        stage = "preflight.initial"
    else:
        _blocked_run(developer_project, (*issues, *_PASSED[2:], _TIMEOUT))
        stage = "tester"
    log = (tmp_path / "llm.jsonl").read_text("utf8").splitlines()
    event = MonitorEvent.model_validate_json(log[-1])
    assert event.event == f"pilot.{stage}.timeout.tool.blocked"
    message = event.model_dump()["message"]
    assert "超时" in message and "工具" in message
