"""隔离任务库中验证工作台开工能力返工，角色由虚构回执驱动。"""

import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from test_development import (
    _AUDIT,
    _BACKEND_TASK,
    _CASES,
    _DOCUMENT,
    _PASSED,
    _assert_permissions,
    _completed,
    _decision,
    _development_plan,
    _set_replies,
)
from test_development import cli as cli

from backend.config import get_development_settings
from workbench.agents import Role
from workbench.agents.role_agents import RolePhase
from workbench.monitor.backend.event_feed import iter_history
from workbench.tools.execution_evidence import VerificationEvidence
from workbench.workflow.delivery_monitor import DeliveryMonitor
from workbench.workflow.entry import (
    ChatRequest,
    decide_development_task,
    get_development_task,
    list_development_task_ids,
    resume_development,
    run_development,
)
from workbench.workflow.intent.development_flow import DevelopmentFlow
from workbench.workflow.intent.role_dispatch import RoleDispatch
from workbench.workflow.task_decisions import TaskDecision, apply_task_decision

_BACKEND = Role.BACKEND_DEVELOPER
_FRONTEND = Role.FRONTEND_DEVELOPER
_FRONTEND_TASK = {
    **_BACKEND_TASK,
    "title": "前端处理空状态",
    "role": _FRONTEND,
}


def _interrupt_at_checkpoint(dispatch: RoleDispatch, flow: DevelopmentFlow, _: object) -> None:
    """让真实前缀调度、签收和监测落盘，再模拟从该断点接手。"""
    assert dispatch.state.task_id == 1
    flow.start_task(1)
    report = dispatch.invoke_report(_BACKEND, "task")
    assert report is not None and report.status == "completed"
    dispatch.save(status="ready", reports=(report,))
    raise SystemExit


@pytest.mark.parametrize(
    "response", ("feasible", "unchanged", "changed_checkpoint", "unauthorized", "cancelled")
)
def test_managed_preflight_reworks_only_unstarted_tasks(
    cli: Mock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, response: str
) -> None:
    settings = get_development_settings().model_copy(update={"standard_tools": True})
    monkeypatch.setattr("backend.config._development", settings)
    document = {
        **_DOCUMENT,
        "acceptance": [_CASES[0], {**_CASES[1], "requires_preflight": True}, _CASES[2]],
    }
    original_first = {**_BACKEND_TASK, "case_ids": [1]}
    original_plan = _development_plan(
        original_first,
        {**_FRONTEND_TASK, "case_ids": [2, 3], "dependsOn": [1]},
    )
    revised_first = original_first
    if response == "changed_checkpoint":
        revised_first = {**original_first, "acceptance": "不再核对列表兼容"}
    reassigned = {**_BACKEND_TASK, "title": "签收开工用例", "case_ids": [2], "dependsOn": [1]}
    revised_plan = _development_plan(
        revised_first,
        {**_FRONTEND_TASK, "case_ids": [3], "dependsOn": [3]},
        reassigned,
    )
    if response == "unauthorized":
        revised_plan = _development_plan(revised_first, {**reassigned, "case_ids": [2, 3]})
    _set_replies(
        cli,
        _decision("execution", _BACKEND, _FRONTEND),
        json.dumps(document),
        original_plan,
        _completed("前置任务已经通过"),
        original_plan if response == "unchanged" else revised_plan,
        _completed("后端开工任务通过"),
        _completed("前端待办通过"),
        _PASSED,
        _AUDIT,
    )
    python = VerificationEvidence(tests_passed=1, verified_targets=("tests/test_demo.py",))
    with (
        patch("workbench.models.codex_process.run_metered", side_effect=cli),
        patch(
            "workbench.tools.execution_evidence._Stage.snapshot",
            side_effect=[
                python,
                python.model_copy(update={"preflight_verified": True}),
                VerificationEvidence(frontend_passed=True),
                python.model_copy(update={"frontend_passed": True}),
                VerificationEvidence(diff_read=True, review_complete=True),
            ],
        ),
    ):
        with (
            patch(
                "workbench.workflow.intent.intent_router.run_plan",
                side_effect=_interrupt_at_checkpoint,
            ),
            pytest.raises(SystemExit),
        ):
            run_development(ChatRequest(text="继续筛选与空状态验收"), execute=True)
        (request_id,) = list_development_task_ids()
        pending = get_development_task(request_id)
        assert pending and pending.state.completed_ids == (1,)
        invoke = RoleDispatch.invoke

        def cancel_after_response(
            dispatch: RoleDispatch, role: Role, phase: RolePhase | None = None
        ) -> str:
            reply = invoke(dispatch, role, phase)
            current = get_development_task(request_id)
            assert role == Role.PROJECT_MANAGER and phase == "breakdown" and current is not None
            apply_task_decision(
                current, TaskDecision(action="cancel", expected_revision=current.revision)
            )
            return reply

        if response == "cancelled":
            monkeypatch.setattr(RoleDispatch, "invoke", cancel_after_response)
        result = resume_development(request_id, expected_revision=pending.revision, execute=True)

    assert result.request_id == request_id and list_development_task_ids() == (request_id,)
    task = get_development_task(request_id)
    assert task is not None
    state = task.state
    rework = state.plan_rework
    assert rework is not None and rework.original == pending.state.breakdown
    assert rework.completed_ids == (1,) and rework.unsupported_ids == (2,)
    assert state.reports[0] == pending.state.reports[0] and state.repair_rounds == 0
    run = state.dispatch_runs[3]
    assert (run.role, run.phase, run.task_id, run.proof) == (
        Role.PROJECT_MANAGER,
        "breakdown",
        None,
        None,
    )
    assert "read-only" in cli.call_args_list[4].args[0]
    rework_input = cli.call_args_list[4].kwargs["prompt"].decode()
    assert '"preflight_case_ids":[2]' in rework_input

    if response == "feasible":
        assert result.status == "routed" and state.status == "completed"
        assert state.completed_ids == (1, 3, 2, 4)
        assert [run.task_id for run in state.receipt_runs()] == [1, 3, 2, 4, None]
        assert state.receipt_runs()[0] == pending.state.receipt_runs()[0]
        assert state.review and state.review.status == "completed"
        monitor = DeliveryMonitor()
        for event in iter_history(tmp_path):
            if event is not None and event.request_id == request_id:
                monitor.add(event)
        assert monitor.matches(state)
    elif response == "cancelled":
        assert state.status == "cancelled" and cli.call_count == 5
        assert state.completed_ids == (1,) and state.receipt_runs() == pending.state.receipt_runs()
    else:
        assert result.status == "unavailable" and state.stop_reason == "preflight_unsupported"
        assert state.completed_ids == (1,) and state.breakdown == pending.state.breakdown
        assert state.receipt_runs() == pending.state.receipt_runs()
        call_count = cli.call_count
        resumed = resume_development(request_id, expected_revision=task.revision, execute=True)
        assert resumed.status == "unavailable" and cli.call_count == call_count == 5


def test_fresh_request_reassigns_preflight_before_first_write(
    cli: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_development_settings().model_copy(update={"standard_tools": True})
    monkeypatch.setattr("backend.config._development", settings)
    document = {
        **_DOCUMENT,
        "acceptance": [{**_CASES[0], "requires_preflight": True}, *_CASES[1:]],
    }
    original = _development_plan(_BACKEND_TASK, _FRONTEND_TASK)
    revised = _development_plan(_BACKEND_TASK, {**_FRONTEND_TASK, "case_ids": [2, 3]})
    _set_replies(
        cli,
        _decision("execution", _BACKEND, _FRONTEND),
        json.dumps(document),
        original,
        revised,
        _completed("后端已签收开工验证"),
        _completed("前端验证通过"),
        _PASSED,
        _AUDIT,
    )
    python = VerificationEvidence(tests_passed=1, verified_targets=("tests/test_demo.py",))
    with (
        patch("workbench.models.codex_process.run_metered", side_effect=cli),
        patch(
            "workbench.tools.execution_evidence._Stage.snapshot",
            side_effect=[
                python.model_copy(update={"preflight_verified": True}),
                VerificationEvidence(frontend_passed=True),
                python.model_copy(update={"frontend_passed": True}),
                VerificationEvidence(diff_read=True, review_complete=True),
            ],
        ),
    ):
        result = run_development(ChatRequest(text="执行筛选和空状态验证"), execute=True)

    assert result.status == "routed" and result.request_id
    task = get_development_task(result.request_id)
    assert task is not None
    rework = task.state.plan_rework
    assert rework is not None and rework.completed_ids == () and rework.unsupported_ids == (2,)
    assert [run.phase for run in task.state.dispatch_runs] == [
        "document",
        "breakdown",
        "breakdown",
        "task",
        "task",
        "test",
        "review",
    ]


@pytest.mark.parametrize("scenario", ("coverage", "roles", "repeated", "malformed", "unmanaged"))
def test_initial_breakdown_corrects_only_a_parsed_plan_once(
    cli: Mock, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    settings = get_development_settings().model_copy(
        update={"standard_tools": scenario != "unmanaged"}
    )
    monkeypatch.setattr("backend.config._development", settings)
    incomplete = _development_plan({**_BACKEND_TASK, "case_ids": [1, 2]})
    valid = _development_plan(_BACKEND_TASK)
    _set_replies(
        cli,
        _decision("execution", _BACKEND),
        json.dumps(_DOCUMENT),
        {"roles": _development_plan(_FRONTEND_TASK), "malformed": "{"}.get(scenario, incomplete),
        incomplete if scenario == "repeated" else valid,
        _completed("按已核验案例开发"),
        _PASSED,
        _AUDIT,
    )
    python = VerificationEvidence(tests_passed=1, verified_targets=("tests/test_demo.py",))
    with (
        patch("workbench.models.codex_process.run_metered", side_effect=cli),
        patch(
            "workbench.tools.execution_evidence._Stage.snapshot",
            side_effect=[
                python,
                python,
                VerificationEvidence(diff_read=True, review_complete=True),
            ],
        ),
    ):
        result = run_development(ChatRequest(text="按验收案例调整实现"), execute=True)

    assert result.request_id
    task = get_development_task(result.request_id)
    assert task is not None and task.state.document is not None
    assert task.state.document.case_ids == (1, 2, 3)
    assert task.state.repair_rounds == 0
    assert task.state.plan_rework is None
    runs = task.state.dispatch_runs
    corrected = scenario not in ("malformed", "unmanaged")
    if corrected:
        assert [(run.role, run.phase, run.task_id) for run in runs[:3]] == [
            (Role.PROJECT_MANAGER, "document", None),
            (Role.PROJECT_MANAGER, "breakdown", None),
            (Role.PROJECT_MANAGER, "breakdown", None),
        ]
        prompt = cli.call_args_list[3].kwargs["prompt"].decode()
        assert '"breakdown_correction":{' in prompt
        assert '"case_ids":[1,2,3]' in prompt
        assert '"roles":["backend_developer","test_engineer"]' in prompt
        assert ("纠正分派角色" if scenario == "roles" else "纠正验收案例覆盖") in prompt

    if scenario in ("coverage", "roles"):
        _assert_permissions(cli, ["read-only"] * 4 + ["workspace-write"] * 2 + ["read-only"])
        assert (result.status, task.state.status) == ("routed", "completed")
        assert task.state.breakdown and task.state.breakdown.tasks[0].case_ids == (1, 2, 3)
        assert [(run.phase, run.task_id) for run in runs[3:]] == [
            ("task", 1),
            ("test", 2),
            ("review", None),
        ]
    else:
        _assert_permissions(cli, ["read-only"] * (4 if corrected else 3))
        assert result.status == "error" and task.state.stop_reason == "invalid_receipt"
        assert not task.state.breakdown and not task.state.reports
        assert [run.phase for run in runs] == (
            ["document", "breakdown"] + (["breakdown"] if corrected else [])
        )


def test_initial_breakdown_correction_preserves_first_run_before_interruption(
    cli: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_development_settings().model_copy(update={"standard_tools": True})
    monkeypatch.setattr("backend.config._development", settings)
    invalid = _development_plan({**_BACKEND_TASK, "case_ids": [1, 2]})
    _set_replies(cli, _decision("execution", _BACKEND), json.dumps(_DOCUMENT), invalid)
    reply = cli.side_effect

    def interrupt(*args: object, **kwargs: object) -> object:
        if cli.call_count == 4:
            (request_id,) = list_development_task_ids()
            task = get_development_task(request_id)
            assert task is not None and task.state.status == "unconfirmed"
            assert [run.phase for run in task.state.dispatch_runs] == ["document", "breakdown"]
            raise SystemExit
        return reply(*args, **kwargs)

    cli.side_effect = interrupt
    with patch("workbench.models.codex_process.run_metered", side_effect=cli):
        with pytest.raises(SystemExit):
            run_development(ChatRequest(text="按验收案例调整实现"), execute=True)
        (request_id,) = list_development_task_ids()
        task = get_development_task(request_id)
        assert task is not None and task.state.status == "unconfirmed"
        resumed = resume_development(request_id, expected_revision=task.revision, execute=True)

    assert resumed.status == "unavailable" and cli.call_count == 4
    _assert_permissions(cli, ["read-only"] * 4)


@pytest.mark.parametrize("host_delivery", [True, False])
def test_frontend_host_delivery_keeps_case_coverage_and_corrects_only_explicit_timing(
    cli: Mock, monkeypatch: pytest.MonkeyPatch, host_delivery: bool
) -> None:
    settings = get_development_settings().model_copy(update={"standard_tools": True})
    monkeypatch.setattr("backend.config._development", settings)
    desktop_case = {
        **_CASES[1],
        "when": "构建后由宿主在桌面页面点击验收回执",
        "expected": "滚动到同一任务的正确回执行",
        "requires_preflight": True,
    }
    if host_delivery:
        desktop_case["verification_phase"] = "host_delivery"
    document = {**_DOCUMENT, "acceptance": [_CASES[0], desktop_case, _CASES[2]]}
    _set_replies(
        cli,
        _decision("execution", _FRONTEND),
        json.dumps(document),
        _development_plan(_FRONTEND_TASK),
        _completed("前端验证通过，现场验收由入口核对"),
        _PASSED,
        _AUDIT,
    )
    with (
        patch("workbench.models.codex_process.run_metered", side_effect=cli),
        patch(
            "workbench.tools.execution_evidence._Stage.snapshot",
            side_effect=[
                VerificationEvidence(frontend_passed=True),
                VerificationEvidence(frontend_passed=True),
                VerificationEvidence(diff_read=True, review_complete=True),
            ],
        ),
    ):
        result = run_development(
            ChatRequest(text="完善验收回执跳转，构建后由宿主在桌面验收"),
            execute=True,
            verify_frontend=True,
        )

    assert result.request_id is not None
    task = get_development_task(result.request_id)
    assert task and task.state.document and task.state.breakdown
    assert task.state.document.case_ids == (1, 2, 3)
    assert [item.case_ids for item in task.state.breakdown.tasks] == [(1, 2, 3), (1, 2, 3)]
    assert task.state.document.cases[1].when == desktop_case["when"]
    assert task.state.document.cases[1].expected == desktop_case["expected"]
    breakdown_input = cli.call_args_list[2].kwargs["prompt"].decode()
    if host_delivery:
        assert result.status == "routed"
        assert task.state.document.host_delivery_cases == (2,)
        assert not task.state.document.preflight_cases
        assert '"host_delivery_case_ids":[2]' in breakdown_input
        assert [run.phase for run in task.state.dispatch_runs] == [
            "document",
            "breakdown",
            "task",
            "test",
            "review",
        ]
        assert task.delivery is None
    else:
        assert result.status == "unavailable" and task.state.stop_reason == "preflight_unsupported"
        assert task.state.document.preflight_cases == {2}
        assert not task.state.document.host_delivery_cases
        assert '"host_delivery_case_ids"' not in breakdown_input
        assert cli.call_count == 3


def test_confirmed_plan_does_not_rework_or_start_roles(
    cli: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_development_settings().model_copy(update={"standard_tools": True})
    monkeypatch.setattr("backend.config._development", settings)
    document = {
        **_DOCUMENT,
        "acceptance": [{**_CASES[0], "requires_preflight": True}, *_CASES[1:]],
    }
    original = _development_plan(_BACKEND_TASK, _FRONTEND_TASK)
    _set_replies(cli, _decision("execution", _BACKEND, _FRONTEND), json.dumps(document), original)
    with patch("workbench.models.codex_process.run_metered", side_effect=cli):
        with (
            patch("workbench.workflow.intent.intent_router.run_plan", side_effect=SystemExit),
            pytest.raises(SystemExit),
        ):
            run_development(ChatRequest(text="执行确认版本的计划"), execute=True)
        (request_id,) = list_development_task_ids()
        pending = get_development_task(request_id)
        assert pending is not None and pending.state.breakdown is not None
        approved, execute = decide_development_task(
            pending,
            TaskDecision(
                action="confirm", expected_revision=pending.revision, authorize_execution=True
            ),
        )
        assert approved.execution_handoff is not None and execute is not None
        cli.reset_mock(side_effect=True)
        cli.side_effect = AssertionError("确认计划受阻时不得调用其他角色")
        result = execute()

    cli.assert_not_called()
    assert result.request_id == request_id and result.status == "unavailable"
    task = get_development_task(request_id)
    assert task is not None and task.state.stop_reason == "preflight_unsupported"
    assert task.state.breakdown == pending.state.breakdown and task.state.plan_rework is None
    assert task.state.dispatch_runs == pending.state.dispatch_runs
