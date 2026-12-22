"""使用虚构来源、独立 SQLite 和无模型的确认流程核对关联修复。"""

import json
import subprocess
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Literal
from unittest.mock import Mock
from uuid import uuid4

import pytest
from dispatch_cases import make_dispatch

from backend.config import DevelopmentLogSettings, DevelopmentSettings
from backend.config.settings import CaptureSettings
from workbench.agents import ROLE_REGISTRY, Role
from workbench.logger import shutdown_llm_logging
from workbench.workflow.chat_request import ChatRequest
from workbench.workflow.intent.intent_recognition import IntentDecision, Target
from workbench.workflow.intent.task_state import (
    StopReason,
    TaskPersistenceError,
    TaskStatus,
)
from workbench.workflow.intent.work_plan import RequirementAnalysis, TaskBreakdown
from workbench.workflow.task_decisions import (
    DecisionDeniedError,
    TaskDecision,
    apply_task_decision,
    get_decision_actions,
)
from workbench.workflow.task_store import (
    DecisionRecord,
    DevelopmentTask,
    RepairOrigin,
    TaskConflictError,
    TaskSession,
    list_development_task_ids,
    read_repair_task,
    read_task_snapshot,
    repair_task_id,
    reserve_repair_task,
)

_GOAL = "核实并修复工作台前端开工签收能力缺口"


@pytest.fixture
def repair_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    path = tmp_path / "repair.db"
    settings = DevelopmentSettings(
        auto_route=False,
        enabled=True,
        allow_writes=True,
        capture=CaptureSettings(enabled=False),
        logging=DevelopmentLogSettings(directory=tmp_path),
    )
    monkeypatch.setattr("workbench.workflow.task_store._get_task_path", lambda: path)
    monkeypatch.setattr("backend.config._development", settings)
    monkeypatch.delenv("JOBPILOT_CODEX_CHILD", raising=False)
    try:
        yield path
    finally:
        shutdown_llm_logging()


def _original(
    *,
    role: Role = Role.FRONTEND_DEVELOPER,
    source: Literal["manual", "chat"] | None = "manual",
    status: TaskStatus = "blocked",
    reason: StopReason = "preflight_unsupported",
    is_evaluation: bool = False,
    requires_preflight: bool = True,
) -> DevelopmentTask:
    analysis = RequirementAnalysis.model_validate(
        {
            "verdict": "ready",
            "goal": "演示过滤功能",
            "scope": "虚构页面和模拟用例",
            "questions": "",
            "reverse": "反向核对异常分支",
            "counterexample": "空输入显示提示",
            "conflict": "界面契约一致",
            "feasibility": "使用隔离夹具",
            "acceptance": (
                {
                    "kind": "normal",
                    "when": "有查询参数",
                    "expected": "按参数返回结果",
                    "requires_preflight": requires_preflight,
                },
                {"kind": "boundary", "when": "无查询参数", "expected": "显示空结果"},
            ),
            "locations": (),
            "single_delivery": None,
        }
    )
    document = analysis.to_document()
    plan = TaskBreakdown.model_validate_json(
        json.dumps(
            {
                "dispatch": make_dispatch(0, 1, 2),
                "tasks": [
                    {
                        "title": "完成过滤功能",
                        "role": role.value,
                        "priority": "P1",
                        "dependsOn": [],
                        "acceptance": document.acceptance,
                        "case_ids": [1, 2],
                    },
                    {
                        "title": "检查过滤结果",
                        "role": "test_engineer",
                        "priority": "P1",
                        "dependsOn": [1],
                        "acceptance": document.acceptance,
                        "case_ids": [1, 2],
                    },
                ],
            }
        )
    )
    session = TaskSession(
        DevelopmentTask.model_validate(
            {
                "request_id": uuid4().hex,
                "request": ChatRequest(text="原任务不得重新派发"),
                "source": source,
                "is_evaluation": is_evaluation,
            }
        )
    )
    session.save(
        status=status,
        stop_reason=reason,
        decision=IntentDecision(
            intent="execution",
            summary="演示过滤功能",
            targets=[
                Target(role=role.value, capability=ROLE_REGISTRY[role].capability, optional=False)
            ],
        ),
        document=document,
        breakdown=plan,
    )
    return session.task


def _origin(task: DevelopmentTask) -> RepairOrigin:
    return RepairOrigin(
        request_id=task.request_id,
        revision=task.revision,
        case_id=uuid4().hex,
        case_version="a" * 64,
        scope="frontend_preflight",
    )


def test_joint_reservations_create_one_task_across_processes(repair_db: Path) -> None:
    original = _original()
    origin = _origin(original)
    script = """
import json, os, sys
from pathlib import Path
from unittest.mock import patch
from workbench.workflow import task_store
os.environ.pop("JOBPILOT_CODEX_CHILD", None)
origin = task_store.RepairOrigin.model_validate_json(sys.argv[2])
with patch.object(task_store, "_get_task_path", return_value=Path(sys.argv[1])):
    task, created = task_store.reserve_repair_task(origin, sys.argv[3])
print(json.dumps([task.request_id, created]))
"""

    def reserve(_: int) -> tuple[str, bool]:
        result = subprocess.run(
            [sys.executable, "-c", script, str(repair_db), origin.model_dump_json(), _GOAL],
            check=True,
            capture_output=True,
            timeout=45,
        )
        request_id, created = json.loads(result.stdout)
        assert isinstance(request_id, str) and type(created) is bool
        return request_id, created

    with ThreadPoolExecutor(max_workers=4) as workers:
        results = list(workers.map(reserve, range(4)))
    assert {number for number, _ in results} == {repair_task_id(original.request_id)}
    assert sum(created for _, created in results) == 1
    child = read_repair_task(original.request_id)
    assert child and child.repair_origin == origin and child.revision == 1
    assert child.state.status == "ready" and child.state.breakdown is None
    assert child.source == "manual" and child.state.decision
    assert {target.role for target in child.state.decision.targets} == {"backend_developer"}
    assert child.state.dispatch_runs == ()
    assert read_task_snapshot(original.request_id) == original
    assert list_development_task_ids() == (child.request_id, original.request_id)


def test_repeat_has_same_cancelled_task_and_cannot_claim_another_case(repair_db: Path) -> None:
    original = _original()
    origin = _origin(original)
    child, created = reserve_repair_task(origin, _GOAL)
    assert created
    session = TaskSession(child)
    session.apply_decision(DecisionRecord(action="cancel", expected_revision=child.revision), None)
    after_cancel, created = reserve_repair_task(origin, _GOAL)
    assert (after_cancel, created) == (session.task, False)
    assert after_cancel.state.status == "cancelled" and after_cancel.repair_origin == origin
    for change in ({"case_id": uuid4().hex}, {"case_version": "b" * 64}):
        incompatible = origin.model_copy(update=change)
        with pytest.raises(TaskConflictError):
            reserve_repair_task(incompatible, _GOAL)
    assert read_task_snapshot(original.request_id) == original
    assert len(list_development_task_ids()) == 2


@pytest.mark.parametrize(
    "source_options",
    [
        {"source": None},
        {"is_evaluation": True},
        {"role": Role.BACKEND_DEVELOPER},
        {"requires_preflight": False},
        {"status": "unconfirmed", "reason": "invalid_receipt"},
        {"status": "blocked", "reason": "preflight_unverified"},
    ],
)
def test_untrusted_or_unconfirmed_origin_cannot_reserve(
    repair_db: Path, source_options: dict[str, Any]
) -> None:
    original = _original(**source_options)
    with pytest.raises(TaskConflictError):
        reserve_repair_task(_origin(original), _GOAL)
    assert read_task_snapshot(original.request_id) == original
    assert read_repair_task(original.request_id) is None
    assert list_development_task_ids() == (original.request_id,)


def test_stale_origin_and_child_process_cannot_reserve(
    repair_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = _original()
    origin = _origin(original)
    stale = origin.model_copy(update={"revision": origin.revision + 1})
    with pytest.raises(TaskConflictError):
        reserve_repair_task(stale, _GOAL)
    monkeypatch.setenv("JOBPILOT_CODEX_CHILD", "1")
    with pytest.raises(TaskConflictError):
        reserve_repair_task(origin, _GOAL)
    assert read_task_snapshot(original.request_id) == original
    assert read_repair_task(original.request_id) is None


def test_confirmation_checks_case_and_source_and_cannot_skip_planning(
    repair_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = _original()
    origin = _origin(original)
    child, created = reserve_repair_task(origin, _GOAL)
    assert created
    verify_case = Mock(side_effect=TaskConflictError("案例版本过期"))
    monkeypatch.setattr("workbench.workflow.repair_entry.validate_repair_case", verify_case)
    decision = TaskDecision(
        action="confirm", expected_revision=child.revision, authorize_execution=False
    )
    with pytest.raises(DecisionDeniedError):
        apply_task_decision(child, decision.model_copy(update={"authorize_execution": True}))
    verify_case.assert_not_called()
    with pytest.raises(TaskConflictError, match="案例版本过期"):
        apply_task_decision(child, decision)
    verify_case.assert_called_once_with(origin)
    assert read_task_snapshot(child.request_id) == child
    verify_case.side_effect = None
    claimed = apply_task_decision(child, decision).task
    assert claimed.repair_origin == origin
    assert claimed.revision == child.revision + 1 and claimed.state.status == "ready"
    assert claimed.timeline[-1].authorized is False and claimed.state.dispatch_runs == ()
    cancelled = apply_task_decision(
        claimed, TaskDecision(action="cancel", expected_revision=claimed.revision)
    )
    assert cancelled.state.status == "cancelled"
    assert read_task_snapshot(original.request_id) == original


def test_first_confirmation_rejects_stale_source(
    repair_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = _original()
    child, _ = reserve_repair_task(_origin(original), _GOAL)
    verify_case = Mock()
    monkeypatch.setattr("workbench.workflow.repair_entry.validate_repair_case", verify_case)
    updated_source = TaskSession(original)
    updated_source.save()
    with pytest.raises(TaskConflictError, match="原任务版本"):
        apply_task_decision(
            child,
            TaskDecision(
                action="confirm", expected_revision=child.revision, authorize_execution=False
            ),
        )
    verify_case.assert_not_called()
    assert read_task_snapshot(child.request_id) == child
    assert read_task_snapshot(original.request_id) == updated_source.task


def test_linked_scope_cannot_be_reclassified_or_accept_free_text(repair_db: Path) -> None:
    original = _original()
    child, _ = reserve_repair_task(_origin(original), _GOAL)
    decision = IntentDecision(
        intent="execution",
        summary="超出范围",
        targets=[Target(role="frontend_developer", capability="frontend", optional=False)],
    )
    session = TaskSession(child)
    with pytest.raises(TaskPersistenceError):
        session.save(decision=decision)
    assert read_task_snapshot(child.request_id) == child
    session.save(status="waiting_confirmation", question="需扩大处理范围吗？")
    assert get_decision_actions(session.task) == ("cancel",)
