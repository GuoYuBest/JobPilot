"""同号开工、独立提案、原生与直连送验的交叉回归。"""

import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
import test_pilot_developer as dev
from test_pilot_lifecycle import (
    _CASES,
    _CHECKS,
    _TASK,
    _advance,
    _query,
    _submit,
)
from test_pilot_lifecycle import approved as approved
from test_pilot_lifecycle import developer_project as developer_project
from test_pilot_lifecycle import developing as developing
from test_pilot_lifecycle import pilot as pilot
from test_pilot_lifecycle import roles as roles
from test_pilot_workflow import _SCOPE, _call

from workbench.agents.pilot_scenarios import PilotScenarioDesign, PilotScenarioMatrix
from workbench.workflow import entry
from workbench.workflow.intent.task_state import WorkspaceBusyError
from workbench.workflow.pilot_acceptance import (
    AcceptanceCoverageError,
    acceptance_evidence,
    check_coverage,
)
from workbench.workflow.pilot_lifecycle import Development, Submit, Verify
from workbench.workflow.pilot_quality_bridge import WorkflowChecks
from workbench.workflow.pilot_scenarios import scenario_rows
from workbench.workflow.pilot_submissions import requires_scenarios, requires_targets
from workbench.workflow.task_store import TaskConflictError, lock_task_store, table_exists
from workbench.workflow.workspace_write import workspace_scope, workspace_write


def test_matrix_limits_and_selection() -> None:
    rows = tuple(
        case.model_copy(update={"criterion": f"A{i}", "when": f"{case.when}{i}"})
        for i in range(1, 9)
        for case in _CASES
    )
    proposal = PilotScenarioDesign(task_id=_TASK, call_id="5" * 32, cases=rows[2::3])
    matrix = PilotScenarioMatrix(
        design=proposal,
        selected=tuple(range(1, 9)),
        cases=tuple(case for case in rows if case.kind != "failure"),
        check_ids=("fixed",) * 24,
    )
    matrix.verify_coverage(_TASK, 8)
    assert len(matrix.scenarios_for("fixed")) == 24 and not matrix.scenarios_for("other")
    with pytest.raises(ValueError, match="A8 failure"):
        matrix.model_copy(update={"selected": tuple(range(1, 8))}).verify_coverage(_TASK, 8)
    incomplete = matrix.model_copy(
        update={
            "cases": matrix.cases[:-2],
            "selected": matrix.selected[:-1],
            "check_ids": ("fixed",) * 21,
        }
    )
    with pytest.raises(ValueError, match="A8 normal.*A8 boundary.*A8 failure.*A8 独立异常"):
        incomplete.verify_coverage(_TASK, 8)
    for selection in [(0,), (1, 1), (True,), (9,)]:
        with pytest.raises(ValueError):
            PilotScenarioMatrix.model_validate(matrix.model_dump() | {"selected": selection})
    with pytest.raises(ValueError):
        PilotScenarioDesign.model_validate(proposal.model_dump() | {"check_id": "fixed"})
    with pytest.raises(ValueError):
        type(rows[0]).model_validate(rows[0].model_dump() | {"expected": "  "})
    with pytest.raises(ValueError, match="未选中"):
        PilotScenarioMatrix(
            design=proposal,
            selected=(1,),
            cases=(rows[0], rows[1], proposal.cases[-1]),
            check_ids=("fixed",) * 4,
        )


def _start_development(approved: Development, *, native: bool, authorized: bool) -> None:
    if native:
        run = dev._claim(
            approved.decision,
            manager_report=approved.manager_report,
            handoff=approved.handoff,
            authorized=authorized,
        )
        assert entry.find_pilot_developer_run(task_id=_TASK) == run
    else:
        assert _advance(event=approved, authorized=authorized).phase == "developing"


@pytest.mark.parametrize("native", [True, False])
def test_matrix_required_before_each_route(approved: Development, native: bool) -> None:
    matrix = approved.handoff.matrix
    assert matrix

    def launch(value: PilotScenarioMatrix | None) -> None:
        handoff = approved.handoff.model_copy(update={"matrix": value})
        _start_development(replace(approved, handoff=handoff), native=native, authorized=True)

    with lock_task_store() as db:
        assert requires_scenarios(db, _TASK) and not requires_scenarios(db, dev._TASK_ID)
        assert requires_targets(db, _TASK) and not requires_targets(db, dev._TASK_ID)
    with pytest.raises(ValueError, match="矩阵"):
        launch(None)
    with pytest.raises(ValueError, match="验证目标.*A1"):
        launch(matrix.model_copy(update={"targets": ()}))
    local_failure = _CASES[2].model_copy(update={"when": "保存时失去权限"})
    for cases, selected, size, message in (
        (_CASES[:1], (1,), 2, "A1 boundary"),
        (_CASES[:1], (1,), 3, "A1 boundary"),
        (_CASES[1:2], (1,), 2, "A1 normal"),
        (_CASES[:2], (), 2, "A1 failure.*A1 独立异常"),
        ((*_CASES[:2], local_failure), (), 3, "A1 独立异常"),
        ((), (1,), 1, "A1 normal.*A1 boundary"),
        ((), (), 0, "A1 normal.*A1 boundary.*A1 failure.*A1 独立异常"),
        (_CASES[:2], (1,), 0, "检查编号.*A1 normal.*A1 boundary.*A1 failure"),
        (_CASES[:2], (1,), 2, "检查编号.*A1 failure"),
        (_CASES[:2], (1,), 4, "检查编号"),
        (_CASES, (), 3, "未选中"),
        ((_CASES[0].model_copy(update={"criterion": "A2"}), _CASES[1]), (1,), 3, "未批准"),
    ):
        with pytest.raises(ValueError, match=message):
            launch(
                matrix.model_copy(
                    update={"cases": cases, "selected": selected, "check_ids": ("fixed",) * size}
                )
            )
    with pytest.raises(ValueError, match="重复"):
        launch(
            matrix.model_copy(
                update={"cases": (_CASES[0], _CASES[0].model_copy(update={"kind": "boundary"}))}
            )
        )
    with pytest.raises(TaskConflictError, match="独立场景"):
        launch(
            matrix.model_copy(
                update={"design": matrix.design.model_copy(update={"call_id": "a" * 32})}
            )
        )
    with pytest.raises(ValueError, match="原任务"):
        launch(
            matrix.model_copy(
                update={"design": matrix.design.model_copy(update={"task_id": dev._TASK_ID})}
            )
        )
    assert _query().phase == "approved"
    launch(matrix)
    with lock_task_store() as db:
        assert [row.origin for row in scenario_rows(db, _TASK)] == ["H1", "H2", "T1"]
        assert _CASES[-1].when not in "\n".join(db.iterdump())


@pytest.mark.parametrize("native", [True, False])
def test_approved_matrix_still_requires_authorization_and_free_workspace(
    approved: Development, developer_project: Path, native: bool
) -> None:
    def assert_writer(owner: str | None) -> None:
        with lock_task_store() as db:
            if not table_exists(db, "workspace_writers"):
                assert owner is None
                return
            writer = db.execute(
                "SELECT request_id FROM workspace_writers WHERE scope=?",
                (workspace_scope(developer_project),),
            ).fetchone()
            assert writer == ((owner,) if owner else None)

    def assert_not_started() -> None:
        assert _query().phase == "approved"
        assert entry.find_pilot_developer_run(task_id=_TASK) is None
        assert (developer_project / dev._PATH).read_text("utf-8") == "before"
        with lock_task_store() as db, pytest.raises(TaskConflictError, match="无法核实原开工场景"):
            scenario_rows(db, _TASK)

    # 同一份已复核的经理回执和已签收的场景设计不能代替宿主本轮授权。
    with pytest.raises(ValueError if native else PermissionError, match="授权"):
        _start_development(approved, native=native, authorized=False)
    assert_not_started()
    assert_writer(None)

    with workspace_write(developer_project, dev._TASK_ID):
        with pytest.raises(WorkspaceBusyError):
            _start_development(approved, native=native, authorized=True)
        assert_not_started()
        assert_writer(dev._TASK_ID)
    log = (developer_project.parent / "llm.jsonl").read_text("utf-8")
    for event in ("pilot.codex.started", "pilot.developer.claimed", "pilot.developer.started"):
        assert event not in log

    _start_development(approved, native=native, authorized=True)
    assert_writer(_TASK if native else None)
    with lock_task_store() as db:
        assert [row.origin for row in scenario_rows(db, _TASK)] == ["H1", "H2", "T1"]


def test_native_single_item_cannot_implicitly_pass(
    approved: Development, developer_project: Path, roles: tuple[Mock, Mock, Mock]
) -> None:
    run = dev._claim(
        approved.decision, manager_report=approved.manager_report, handoff=approved.handoff
    )
    entry.record_pilot_developer_stage(run=run, status="started")
    (developer_project / dev._PATH).write_text("candidate", encoding="utf-8")
    dev._status(run, "ready")
    for checks in (
        (),
        (replace(_CHECKS[0], acceptance=()),),
        (replace(_CHECKS[0], scenarios=()),),
        (replace(_CHECKS[0], assertions=()),),
    ):
        with pytest.raises(AcceptanceCoverageError):
            entry.claim_pilot_tester(
                developer_run=run,
                check_ids=("fixed",),
                checks=checks,
                authorized=True,
                role_available=True,
            )
    plan = WorkflowChecks(checks=_CHECKS, review_scope=_SCOPE)
    result = _call(run, checks=json.loads(plan.model_dump_json())["checks"])
    assert result["status"] == "review_passed"
    assert result["acceptance"]["A1"]["scenarios"]["T1"] == {
        "kind": "failure",
        "check_id": "fixed",
        "outcome": "passed",
    }
    assert "T1 A1 failure fixed" in roles[2].call_args.kwargs["message"]
    assert "tests/test_example.py L1 版本 v1 断言 内容更新" in roles[2].call_args.kwargs["message"]
    for case in _CASES:
        assert case.expected in roles[2].call_args.kwargs["message"]


def test_cannot_replace_planned_cases_or_claim_missing_assertions(
    developing: Development, roles: tuple[Mock, Mock, Mock]
) -> None:
    matrix = developing.handoff.matrix
    assert matrix
    for value in (None, matrix.model_copy(update={"check_ids": ("other",) * 3})):
        changed = replace(
            developing, handoff=developing.handoff.model_copy(update={"matrix": value})
        )
        with pytest.raises(TaskConflictError, match="场景"):
            _advance(event=Submit(changed, True))
    run = _submit(developing)
    check = _CHECKS[0]
    invalid = (
        replace(check, check_id="new"),
        replace(check, assertions=()),
        replace(check, targets=("tests/test_example.py::test_one",)),
        replace(check, scenarios=_CASES[:2]),
        replace(check, scenarios=(*_CASES, _CASES[0])),
        replace(
            check, scenarios=(*_CASES[:2], _CASES[-1].model_copy(update={"expected": "仍可写"}))
        ),
        replace(check, operation="frontend_types", targets=()),
    )
    for item in invalid:
        result = _advance(event=Verify(run, (item,), _SCOPE))
        assert result.phase == "preflight"
    for role in roles:
        role.assert_not_called()
    final = _advance(event=Verify(run, _CHECKS, _SCOPE))
    assert final.phase == "delivery" and final.state and final.state.test
    original = final.state.test.run
    with lock_task_store() as db, db:
        assert acceptance_evidence(db, original, delivery=True)
        stale = original.model_copy(update={"candidate_tree": "f" * 40})
        assert acceptance_evidence(db, stale) == {}
        with pytest.raises(TaskConflictError):
            acceptance_evidence(db, stale, delivery=True)
        db.execute("SAVEPOINT signed_design")
        db.execute("DELETE FROM pilot_scenario_designs WHERE task_id=?", (_TASK,))
        with pytest.raises(TaskConflictError):
            acceptance_evidence(db, original, delivery=True)
        db.execute("ROLLBACK TO signed_design")
        db.execute("UPDATE pilot_scenario_matrices SET cases='[]' WHERE task_id=?", (_TASK,))
        with pytest.raises(TaskConflictError):
            check_coverage(db, _TASK, _CHECKS)
        db.execute("DELETE FROM pilot_scenario_matrices WHERE task_id=?", (_TASK,))
        with pytest.raises(TaskConflictError):
            acceptance_evidence(db, original, delivery=True)
