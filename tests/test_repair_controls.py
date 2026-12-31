"""V4 在隔离任务上对照暂停、丢失返回结果、超额审批与同号重设。"""

from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, call

import pytest
import test_pilot_developer as dev
import test_pilot_lifecycle as lifecycle
import test_pilot_repair as native
from test_pilot_developer import developer_project as developer_project
from test_pilot_graph import roles as roles
from test_pilot_lifecycle import approved as approved
from test_pilot_lifecycle import developing as developing
from test_pilot_lifecycle import pilot as pilot
from test_pilot_workflow import _SCOPE
from test_recovery_evidence import _FIRST, _SECOND, _reply
from test_recovery_evidence import isolated_evidence as isolated_evidence

from workbench.agents.development_check import SelfCheck
from workbench.tools.tool_scope import ToolError
from workbench.workflow import entry, pilot_lifecycle, pilot_test_checks
from workbench.workflow.pilot_codex import (
    ManualRepairApproval,
    find_manual_repair,
    return_codex_candidate,
)
from workbench.workflow.pilot_developer import PilotDeveloperRun
from workbench.workflow.pilot_investigation import matches_pilot_investigation
from workbench.workflow.pilot_lifecycle import Development, LifecycleResult, Repair, Verify
from workbench.workflow.pilot_tester import PilotTestRetry, _snapshot_candidate
from workbench.workflow.task_store import TaskConflictError, read_store_snapshot, table_exists

_PLAN = (_FIRST, _SECOND)
_IDS = ("fixed", "second")


def _saved_task() -> tuple[str, ...]:
    with read_store_snapshot() as db:
        assert db is not None
        return tuple(db.iterdump())


def _lose_return(verify: Verify, monkeypatch: pytest.MonkeyPatch) -> None:
    """注入点在签收与检查点保存之后，调用方收不到本次验收的返回值。"""
    handoff = pilot_lifecycle._handoff

    def interrupted(
        current: LifecycleResult,
        submission_id: str,
        action: str | None = None,
        *,
        resume_id: str | None = None,
    ) -> str | None:
        result = handoff(current, submission_id, action, resume_id=resume_id)
        if current.phase == "repair" and action is None:
            raise TimeoutError("验收返回中断")
        return result

    with monkeypatch.context() as fault:
        fault.setattr(pilot_lifecycle, "_handoff", interrupted)
        with pytest.raises(TimeoutError, match="验收返回中断"):
            lifecycle._advance(event=verify)


def test_pause_after_signed_failure_and_replan_same_task(
    developer_project: Path,
    developing: Development,
    pilot: Mock,
    roles: tuple[Mock, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe, tester, reviewer = roles
    check = Mock(side_effect=ToolError("check_failed", "1 failed", 1))
    monkeypatch.setitem(pilot_test_checks._PYTHON, "pytest", check)
    tester.side_effect = _reply(developer_project, "failed", _IDS)
    run = lifecycle._submit(developing)
    previous: tuple[PilotDeveloperRun, ManualRepairApproval] | None = None
    baseline = developing.handoff.baseline_commit
    trees: set[str] = set()
    for number in range(5):
        verify = Verify(run, _PLAN, _SCOPE)
        if number < 3:
            lifecycle._advance(event=verify)
        else:
            _lose_return(verify, monkeypatch)
        saved = _saved_task()
        failure = lifecycle._query()
        state = failure.state
        assert failure.run == run and failure.phase == "repair" and failure.failed_checks == _IDS
        assert state and state.test and state.test.state == "failed" and not state.review
        assert state.repair_round == number and state.test.run.developer_call_id == run.call_id
        tree = state.test.run.candidate_tree
        assert tree not in trees
        trees.add(tree)
        manual = None
        if number >= 3:
            assert state.recovery == "manual_approval"
            pending = lifecycle._waiting_ids(developer_project, "manual_approval")
            assert len(pending) == 1
            assert _snapshot_candidate(baseline)[0] == tree
            with read_store_snapshot() as db:
                assert db is not None
                assert db.execute("SELECT request_id FROM workspace_writers").fetchall() == [
                    (run.task_id,)
                ]
                assert db.execute(
                    "SELECT count(*),count(returned) FROM pilot_codex_candidates WHERE task_id=?",
                    (run.task_id,),
                ).fetchone() == (number + 1, number)
            # 暂停和未知效果优先。即使方案有新依据，也只读回原件。
            hold = SelfCheck(
                source="formal",
                is_paused=True,
                has_unknown_effect=True,
                impact="design",
                current=None,
                previous=None,
                has_new_evidence=True,
            )
            assert hold.advise() == "preserve"
            assert lifecycle._query() == failure and find_manual_repair(run) is None
            if previous:
                assert find_manual_repair(previous[0]) == previous[1]
            assert _saved_task() == saved
            assert hold.model_copy(update={"is_paused": False}).advise() == "verify_original"
            assert lifecycle._query() == failure
            # 恢复核查后，单有方案、沿用上次批准或伪造审查关联均不能接回。
            assert developing.decision.action == "finish"
            with pytest.raises(TaskConflictError, match="上限"):
                lifecycle._advance(event=Repair(run, True))
            if previous:
                with pytest.raises(TaskConflictError, match="不符"):
                    lifecycle._advance(event=Repair(run, True, previous[1]))
            manual = ManualRepairApproval(
                approval_id=str(number) * 32,
                confirmed=True,
                test=state.test.run,
                review_call_id=None,
            )
            bad = manual.model_copy(update={"review_call_id": "f" * 32})
            with pytest.raises(TaskConflictError, match="不符"):
                lifecycle._advance(event=Repair(run, True, bad))
            assert _saved_task() == saved and _snapshot_candidate(baseline)[0] == tree
            assert lifecycle._waiting_ids(developer_project, "manual_approval") == pending
            assert probe.call_count == tester.call_count == number + 1
            assert check.call_count == 2 * (number + 1)
            reviewer.assert_not_called()
            previous = (run, manual)
        assert lifecycle._advance(event=Repair(run, True, manual)).phase == "revising"
        assert find_manual_repair(run) == manual
        (developer_project / dev._PATH).write_text(f"redesign {number + 1}", encoding="utf-8")
        # 重设不能遗漏第二条失败。拒签后原候选仍然可查。
        if number == 4:
            before = _saved_task()
            with pytest.raises(ValueError, match="完整覆盖"):
                lifecycle._advance(event=lifecycle._revision(developing, run, "fixed"))
            assert _saved_task() == before
        revision = lifecycle._revision(developing, run, *_IDS)
        submitted = lifecycle._advance(event=revision)
        assert submitted.phase == "preflight" and submitted.run and submitted.run != run
        assert submitted.run.task_id == run.task_id and submitted.state and revision.investigation
        assert submitted.state.candidate_tree and matches_pilot_investigation(
            task_id=run.task_id,
            call_id=submitted.run.call_id,
            tree=submitted.state.candidate_tree,
            investigation=revision.investigation,
        )
        run = submitted.run

    reviewer.assert_not_called()
    tester.side_effect = _reply(developer_project, "passed", _IDS)
    check.side_effect = [f"{item.targets[0]}: 1 passed" for item in _PLAN]
    done = lifecycle._advance(event=Verify(run, _PLAN, _SCOPE))
    assert done.phase == "delivery" and done.state and done.state.repair_round == 5
    final = done.state
    assert final.test and final.test.state == "passed" and final.test.run.check_ids == _IDS
    assert final.review and final.review.state == "passed" and final.candidate_tree not in trees
    assert final.test.run.candidate_tree == final.review.run.candidate_tree == final.candidate_tree
    assert final.review.run.test_call_id == final.test.run.call_id
    assert check.call_args_list == [call(developer_project, list(c.targets)) for c in _PLAN] * 6
    assert probe.call_count == tester.call_count == 6 and pilot.call_count == 2
    reviewer.assert_called_once()


def test_recovered_tool_does_not_clear_signed_failure(
    developer_project: Path,
    developing: Development,
    roles: tuple[Mock, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe, tester, reviewer = roles
    run = lifecycle._submit(developing)
    check = Mock(side_effect=[ToolError("check_failed", "1 failed", 1), ToolError("timeout")])
    monkeypatch.setitem(pilot_test_checks._PYTHON, "pytest", check)
    tester.side_effect = _reply(developer_project, "blocked", _IDS)
    verify = Verify(run, _PLAN, _SCOPE)
    blocked = lifecycle._advance(event=verify)
    assert blocked.failed_checks == ("fixed",) and blocked.state and blocked.state.test
    assert blocked.state.reason == "mixed.timeout" and blocked.state.recovery == "manual_check"
    saved = _saved_task()
    # 只有技术故障消失，不能借此把正式失败再执行一次。
    check.side_effect = [
        ToolError("check_failed", "1 failed", 1),
        f"{_SECOND.targets[0]}: 1 passed",
    ]
    assert lifecycle._advance(event=verify) == blocked
    retry = PilotTestRetry(
        blocked_call_id=blocked.state.test.run.call_id,
        execution_stopped=True,
        recovery_verified=True,
    )
    with pytest.raises(TaskConflictError, match="已确认失败"):
        lifecycle._advance(
            event=replace(
                verify, test_retry=retry, checks=(_FIRST, replace(_SECOND, timeout_seconds=180))
            )
        )
    with pytest.raises(TaskConflictError):
        lifecycle._advance(event=Repair(run, True))
    assert _saved_task() == saved and lifecycle._query().failed_checks == ("fixed",)
    assert check.call_count == 2
    tester.assert_called_once()
    probe.assert_called_once()
    reviewer.assert_not_called()


def test_native_failure_cannot_use_direct_manual_approval(
    developer_project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invoke = Mock(side_effect=AssertionError("不应触发总控"))
    monkeypatch.setattr(entry, "_invoke_pilot", invoke)
    test = native._first_test(developer_project)
    native._record_failed(test)
    run = PilotDeveloperRun(task_id=test.task_id, call_id=test.developer_call_id)
    manual = ManualRepairApproval(
        approval_id="a" * 32, confirmed=True, test=test, review_call_id=None
    )
    before = _saved_task()
    with pytest.raises(TaskConflictError, match="Codex 候选"):
        return_codex_candidate(run=run, authorized=True, execution_stopped=True, manual=manual)
    assert entry.find_pilot_repair_history(task_id=run.task_id) == ()
    assert find_manual_repair(run) is None and _saved_task() == before
    with read_store_snapshot() as db:
        assert db is not None and not table_exists(db, "pilot_manual_repairs")
    invoke.assert_not_called()
