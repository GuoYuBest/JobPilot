"""N18 在隔离 Git 和任务库回读实际签收，角色、身份与检查工具均用虚构数据。"""

import json
from collections.abc import Callable
from contextlib import redirect_stdout
from dataclasses import replace
from functools import partial
from io import StringIO
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID

import pytest
import test_pilot_acceptance as acceptance
import test_pilot_developer as dev
import test_pilot_lifecycle as lifecycle
from pydantic import ValidationError
from test_pilot_acceptance import items as items
from test_pilot_acceptance import multiple as multiple
from test_pilot_developer import developer_project as developer_project
from test_pilot_graph import _call
from test_pilot_graph import roles as roles
from test_pilot_lifecycle import approved as approved
from test_pilot_lifecycle import developing as developing
from test_pilot_lifecycle import pilot as pilot
from test_pilot_workflow import _SCOPE, _TARGET, _fake_tester
from test_pilot_workflow import ready as ready

from workbench.workflow import pilot_test_checks
from workbench.workflow.delivery_check import DeliveryExecution, verify_delivery
from workbench.workflow.pilot_developer import PilotDeveloperRun
from workbench.workflow.pilot_lifecycle import Development, Repair, Submit
from workbench.workflow.pilot_state import PilotState, read_pilot_state
from workbench.workflow.pilot_test_checks import PilotApprovedCheck
from workbench.workflow.pilot_tester import PilotTesterRun
from workbench.workflow.task_store import TaskConflictError, lock_task_store

_SECOND = PilotApprovedCheck("extra", "pytest", (_TARGET + "::test_two",), timeout_seconds=90)
_PLAN = (*lifecycle._CHECKS, _SECOND)


def _executions(
    state: PilotState,
) -> tuple[DeliveryExecution, DeliveryExecution, DeliveryExecution]:
    assert state.phase == "delivery" and state.test and state.review and state.candidate_tree
    run = state.developer_run
    record = partial(DeliveryExecution, task_id=run.task_id, candidate_tree=state.candidate_tree)
    return (
        record(
            call_id=run.call_id,
            actor_ids=frozenset({UUID(int=1), UUID(int=2)}),
            started_order=1,
            finished_order=2,
        ),
        record(
            call_id=state.test.run.call_id,
            actor_ids=frozenset({UUID(int=3)}),
            started_order=3,
            finished_order=4,
        ),
        record(
            call_id=state.review.run.call_id,
            actor_ids=frozenset({UUID(int=4)}),
            started_order=5,
            finished_order=6,
        ),
    )


def _check_independence(state: PilotState) -> None:
    records = _executions(state)

    def changed(index: int, **update: object) -> None:
        stages = list(records)
        stages[index] = stages[index].model_copy(update=update)
        verify_delivery(
            state.developer_run,
            direct=True,
            checks=_PLAN,
            developer=stages[0],
            tester=stages[1],
            reviewer=stages[2],
        )

    for index, record in enumerate(records):
        for field, value in (
            ("task_id", dev._TASK_ID),
            ("candidate_tree", "f" * 40),
            ("call_id", "b" * 32),
        ):
            with pytest.raises(TaskConflictError, match="同一任务|原件"):
                changed(index, **{field: value})
        for key, invalid in (
            ("actor_ids", frozenset()),
            ("actor_ids", frozenset({None})),
            ("started_order", None),
            ("finished_order", True),
        ):
            with pytest.raises(ValidationError):
                changed(index, **{key: invalid})
        for actor in (UUID(int=0), UUID(record.call_id)):
            with pytest.raises(TaskConflictError, match="身份"):
                changed(index, actor_ids=frozenset({actor}))
    for index, shared in ((1, 2), (2, 1), (2, 3)):
        with pytest.raises(TaskConflictError, match="身份"):
            changed(index, actor_ids=records[index].actor_ids | {UUID(int=shared)})
    for start, finish in ((1, 2), (3, 6), (4, 6), (6, 6), (7, 6)):
        with pytest.raises(TaskConflictError, match="独测签收"):
            changed(2, started_order=start, finished_order=finish)
    with pytest.raises(TaskConflictError, match="完成开发"):
        changed(1, started_order=2)


def _check_originals(state: PilotState) -> None:
    developer, tester, reviewer = _executions(state)
    verify = partial(
        verify_delivery,
        state.developer_run,
        direct=True,
        checks=_PLAN,
        developer=developer,
        tester=tester,
        reviewer=reviewer,
    )
    for plan in (_PLAN[::-1], _PLAN[:1], ()):
        with pytest.raises(ValueError, match="顺序"):
            verify(checks=plan)
    for changed in (
        replace(_SECOND, targets=(_TARGET + "::test_other",)),
        replace(_SECOND, before_tester_claim=True),
    ):
        with pytest.raises(TaskConflictError, match="首次独测"):
            verify(checks=(_PLAN[0], changed))
    with pytest.raises(TaskConflictError, match="预算"):
        verify(checks=(_PLAN[0], replace(_SECOND, timeout_seconds=91)))
    with lock_task_store() as db:
        for statement, args, expected in (
            ("UPDATE pilot_audit_history SET test_call_id=?", ("f" * 32,), "候选"),
            ("UPDATE pilot_audit_history SET developer_call_id=?", ("f" * 32,), "独立只读审查"),
            ("UPDATE pilot_audit_history SET candidate_tree=?", ("f" * 40,), "候选"),
            ("UPDATE pilot_acceptance SET review_call_id=NULL", (), "逐项通过"),
            ("UPDATE pilot_tester_runs SET results=NULL", (), "独测证据"),
            ("DELETE FROM pilot_audit_history", (), "原件"),
            ("DELETE FROM pilot_codex_candidates", (), "开发路径"),
        ):
            db.execute("SAVEPOINT damage")
            assert db.execute(statement, args).rowcount == 1
            count = db.total_changes
            with pytest.raises(TaskConflictError, match=expected):
                verify()
            assert db.total_changes == count
            db.execute("ROLLBACK TO damage")
            db.execute("RELEASE damage")


def test_current_candidate_requires_independent_receipts_and_original_plan(
    developer_project: Path,
    developing: Development,
    roles: tuple[Mock, Mock, Mock],
    pilot: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def exercise(
        task_id: str, *, run: PilotTesterRun, on_started: Callable[[], None], **_: object
    ) -> str:
        assert task_id == lifecycle._TASK and run.check_ids == ("fixed", "extra")
        (mailbox,) = (developer_project / "output/tests").glob("pilot-sandbox-*")
        on_started()
        results = []
        for key in run.check_ids:
            with redirect_stdout(StringIO()) as output:
                assert pilot_test_checks.main((mailbox.name, key)) == 0
            assert output.getvalue() == "passed\n"
            results.append({"check_id": key, "outcome": "passed"})
        return dev._test_report(run, results=results)

    check = Mock(side_effect=lambda root, targets: f"{', '.join(targets)}: 1 passed")
    monkeypatch.setitem(pilot_test_checks._PYTHON, "pytest", check)
    roles[1].side_effect = exercise
    result = lifecycle._advance(event=Submit(developing, True, checks=_PLAN, review_scope=_SCOPE))
    state = result.state
    assert state and result.run
    developer, tester, reviewer = _executions(state)
    verify = partial(
        verify_delivery,
        result.run,
        direct=True,
        checks=_PLAN,
        developer=developer,
        tester=tester,
        reviewer=reviewer,
    )
    with lock_task_store() as db:
        count = db.total_changes
        assert verify() is None
        with pytest.raises(TaskConflictError, match="开发路径"):
            verify(direct=False)
        _check_independence(state)
        assert db.total_changes == count
    _check_originals(state)
    with monkeypatch.context() as other:
        other.setenv("CODEX_THREAD_ID", dev._TASK_ID)
        with pytest.raises(PermissionError, match="原交付宿主"):
            verify()
    (developer_project / dev._PATH).write_text("changed after review", encoding="utf-8")
    with pytest.raises(TaskConflictError, match="候选"):
        verify()
    assert read_pilot_state(result.run, recorded_only=True) == state
    assert dev._git(developer_project, "diff", "--cached", "--name-only") == ""
    assert dev._git(developer_project, "rev-parse", "HEAD") == state.baseline_commit
    assert pilot.call_count == 2 and check.call_count == 2
    for role in roles:
        role.assert_called_once()


def test_revised_tree_requires_fresh_test_then_review(
    developer_project: Path,
    developing: Development,
    roles: tuple[Mock, Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 首版止于独测失败，原独测号尚未被审查唯一索引占用，可单改新版审查的引用。
    _, retest, reviewer = roles
    plan = lifecycle._CHECKS
    with monkeypatch.context() as initial:
        tester = _fake_tester(initial, developer_project, fails=True)
        first = lifecycle._advance(event=Submit(developing, True, checks=plan, review_scope=_SCOPE))
    assert first.phase == "repair" and first.run and first.state
    assert first.state.test and first.state.test.state == "failed" and not first.state.review
    reviewer.assert_not_called()
    assert lifecycle._advance(event=Repair(first.run, True)).phase == "revising"
    (developer_project / dev._PATH).write_text("corrected example", encoding="utf-8")
    revision = lifecycle._revision(developing, first.run, "fixed")
    final = lifecycle._advance(event=replace(revision, checks=plan, review_scope=_SCOPE))
    assert final.run and final.state and final.state.test and final.state.review
    assert final.state.candidate_tree != first.state.candidate_tree
    assert final.state.test.run.call_id != first.state.test.run.call_id
    assert final.state.review.run.test_call_id == final.state.test.run.call_id
    developer, tester_record, reviewer_record = _executions(final.state)
    verify = partial(
        verify_delivery,
        final.run,
        direct=True,
        checks=plan,
        developer=developer,
        tester=tester_record,
        reviewer=reviewer_record,
    )
    with lock_task_store() as db:
        db.execute("SAVEPOINT old_reference")
        assert (
            db.execute(
                "UPDATE pilot_audit_history SET test_call_id=? WHERE call_id=?",
                (first.state.test.run.call_id, reviewer_record.call_id),
            ).rowcount
            == 1
        )
        with pytest.raises(TaskConflictError, match="只读审查与交付候选不一致"):
            verify()
        db.execute("ROLLBACK TO old_reference")
        db.execute("RELEASE old_reference")
    verify()
    tester.assert_called_once()
    retest.assert_called_once()
    reviewer.assert_called_once()


def test_native_itemized_evidence_requires_matching_route_and_developer(
    multiple: PilotDeveloperRun, roles: tuple[Mock, Mock, Mock]
) -> None:
    original = roles[2].side_effect

    def review(*args: object, **kwargs: object) -> str:
        report = json.loads(original(*args, **kwargs))
        return json.dumps(report | {"summary": "A1,A2 | 逐项核实两类调用"})

    roles[2].side_effect = review
    assert _call(multiple, checks=[acceptance._CHECK])["status"] == "review_passed"
    developer, tester, reviewer = _executions(read_pilot_state(multiple))
    plan = PilotApprovedCheck("fixed", "pytest", (_TARGET,), acceptance=acceptance._ITEMS)
    verify = partial(
        verify_delivery,
        direct=False,
        checks=(plan,),
        developer=developer,
        tester=tester,
        reviewer=reviewer,
    )
    verify(multiple)
    with pytest.raises(TaskConflictError, match="开发路径"):
        verify(multiple, direct=True)
    with pytest.raises(TaskConflictError, match="同一任务"):
        verify(multiple.model_copy(update={"task_id": dev._OTHER}))
    with pytest.raises(TaskConflictError, match="原件"):
        verify(multiple.model_copy(update={"call_id": dev._OTHER}))
    for role in roles:
        role.assert_called_once()


def test_legacy_passed_without_itemized_evidence_is_insufficient(
    ready: PilotDeveloperRun, roles: tuple[Mock, Mock, Mock]
) -> None:
    assert _call(ready)["status"] == "review_passed"
    developer, tester, reviewer = _executions(read_pilot_state(ready))
    with pytest.raises(TaskConflictError, match="缺少可核实的逐项验收证据"):
        verify_delivery(
            ready,
            direct=False,
            checks=(PilotApprovedCheck("fixed", "pytest", (_TARGET,)),),
            developer=developer,
            tester=tester,
            reviewer=reviewer,
        )
    for role in roles:
        role.assert_called_once()
