"""工作台建议契约、优先级、前置验收和重复分派的离线测试。"""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from core.development.task_schedule import TaskSchedule
from core.intent import RouteResult, WorkProposal
from core.monitor import get_monitor_url
from core.roles import Role

_TASK = {
    "title": "检查演示页面",
    "role": "code_reviewer",
    "priority": "P1",
    "dependsOn": [],
    "acceptance": "列出越界修改",
}


def _proposal(**changes: object) -> str:
    return json.dumps(
        {
            "goal": "演示页面增加筛选",
            "scope": "保留原列表",
            "acceptance": "清空条件还原",
            "questions": "",
            "reverse": "当前需逐项查找",
            "counterexample": "匹配为空",
            "conflict": "不可修改存储",
            "feasibility": "已有演示数据",
            "comparison": "",
            "ab": "",
            "tasks": [_TASK],
            **changes,
        }
    )


def test_priority_evaluated_after_each_dependency_and_identity_preserved() -> None:
    tasks = [
        {**_TASK, "priority": "P0", "dependsOn": [2, 3]},
        {**_TASK, "priority": "P2"},
        _TASK,
        _TASK,
        {**_TASK, "priority": "P2"},
    ]
    proposal = WorkProposal.model_validate_json(_proposal(tasks=tasks))
    assert proposal.get_task_order() == (3, 4, 2, 1, 5)
    assert proposal.model_dump(mode="json", by_alias=True)["tasks"] == tasks


def test_pending_questions_or_empty_tasks_never_start_a_schedule() -> None:
    for text in (_proposal(tasks=[]), _proposal(tasks=[], questions="哪个页面？", goal="")):
        assert WorkProposal.model_validate_json(text).get_task_order() == ()
        with pytest.raises(ValueError):
            TaskSchedule(text, confirmed=True)
    with pytest.raises(ValueError):
        TaskSchedule(_proposal())
    with pytest.raises(ValidationError):
        WorkProposal.model_validate_json(_proposal()[:-1])


@pytest.mark.parametrize(
    "changes",
    [
        {"execute": True},
        {"confirmed": True},
        {"status": "completed"},
        {"original": "覆盖"},
        {"questions": "哪个页面？"},
        {"reverse": "  "},
        {"goal": None},
        {"feasibility": ""},
        {"ab": {"result": "胜出"}},
        {"tasks": [{**_TASK, "dependsOn": [2]}, {**_TASK, "dependsOn": [1]}, _TASK]},
    ],
)
def test_rejects_invalid_plan(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        TaskSchedule(_proposal(**changes), confirmed=True)


@pytest.mark.parametrize(
    "changes",
    [
        {"role": "unknown"},
        {"priority": "P3"},
        {"title": " "},
        {"acceptance": ""},
        {"request_id": "fake"},
        {"id": 2},
        {"dependsOn": [0]},
        {"dependsOn": [1]},
        {"dependsOn": [3]},
        {"dependsOn": [2, 2]},
        {"dependsOn": ["2"]},
        {"dependsOn": [False]},
        {"dependsOn": [2.0]},
    ],
)
def test_rejects_invalid_task(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        WorkProposal.model_validate_json(_proposal(tasks=[{**_TASK, **changes}, _TASK]))


def _review() -> RouteResult:
    return RouteResult(
        status="routed",
        roles=(Role.CODE_REVIEWER,),
        intent="discussion",
        message="只读建议",
        request_id="example",
        monitor_url=get_monitor_url("example"),
    )


def test_concurrent_handoff_claims_once_and_reused_receipt_cannot_advance() -> None:
    schedule = TaskSchedule(_proposal(tasks=[_TASK, _TASK]), confirmed=True)
    entered, release = Event(), Event()

    def respond(*args: object, **kwargs: object) -> RouteResult:
        entered.set()
        assert release.wait(5)
        return _review()

    with (
        patch("core.development.task_schedule.run_development", side_effect=respond) as run,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        pending = pool.submit(schedule.dispatch_task, 1, "只读审查")
        try:
            assert entered.wait(5)
            assert schedule.get_progress()[0].status == "running"
            with pytest.raises(ValueError):
                schedule.dispatch_task(1, "重复审查")
            with pytest.raises(ValueError):
                schedule.accept_task(1, "example")
        finally:
            release.set()
        assert pending.result().status == "routed"
        run.assert_called_once()
        schedule.accept_task(1, "example")
        assert schedule.dispatch_task(2, "只读审查").status == "error"
        assert schedule.get_progress()[1].status == "stopped"
        with pytest.raises(ValueError):
            schedule.accept_task(2, "example")


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "error"},
        {"status": "unavailable"},
        {"intent": "execution"},
        {"roles": (Role.PROJECT_MANAGER,)},
        {"request_id": "-"},
        {"request_id": None},
        {"monitor_url": get_monitor_url("other")},
    ],
)
def test_unconfirmed_handoff_stops_following_work(changes: dict[str, object]) -> None:
    schedule = TaskSchedule(_proposal(tasks=[_TASK, _TASK]), confirmed=True)
    reply = _review().model_copy(update=changes)
    with patch("core.development.task_schedule.run_development", return_value=reply) as run:
        assert schedule.dispatch_task(1, "只读审查").status != "routed"
        assert schedule.get_progress()[0].status == "stopped"
        with pytest.raises(ValueError):
            schedule.accept_task(1, "example")
        for number in (1, 2):
            with pytest.raises(ValueError):
                schedule.dispatch_task(number, "重新审查")
        run.assert_called_once()


def test_exception_after_handoff_does_not_requeue() -> None:
    schedule = TaskSchedule(_proposal(), confirmed=True)
    with patch("core.development.task_schedule.run_development", side_effect=OSError) as run:
        with pytest.raises(OSError):
            schedule.dispatch_task(1, "只读审查")
        assert schedule.get_progress()[0].status == "stopped"
        with pytest.raises(ValueError):
            schedule.dispatch_task(1, "重试")
        run.assert_called_once()


def test_missing_execution_review_stops_before_acceptance() -> None:
    role = Role.TEST_ENGINEER
    schedule = TaskSchedule(_proposal(tasks=[{**_TASK, "role": role}]), confirmed=True)
    reply = _review().model_copy(update={"intent": "execution", "roles": (role,)})
    with patch("core.development.task_schedule.run_development", return_value=reply):
        result = schedule.dispatch_task(1, "运行测试", execute=True)
        assert result.status == "error" and schedule.get_progress()[0].status == "stopped"
        with pytest.raises(ValueError):
            schedule.accept_task(1, "example")


def test_oversized_context_is_rejected_before_dispatch_without_truncation() -> None:
    schedule = TaskSchedule(_proposal(scope="x" * 4096 + "不能写入"), confirmed=True)
    with patch("core.development.task_schedule.run_development") as run:
        with pytest.raises(ValidationError):
            schedule.dispatch_task(1, "审查")
        run.assert_not_called()
        assert schedule.get_progress()[0].status == "pending"
