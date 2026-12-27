import json

import pytest
from dispatch_cases import make_dispatch
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from workbench.agents import Role
from workbench.workflow.intent.handoff import project_material
from workbench.workflow.intent.intent_recognition import IntentDecision
from workbench.workflow.intent.intent_router import get_router, match_roles
from workbench.workflow.intent.task_state import TaskState

_BACKEND = ("backend_developer", "backend")
_FRONTEND = ("frontend_developer", "frontend")


def _decision(intent: str, *targets: tuple[str, str], question: str | None = None) -> str:
    return json.dumps(
        {
            "intent": intent,
            "summary": "模型概括",
            "targets": [
                {"role": role, "capability": capability, "optional": False}
                for role, capability in targets
            ],
            "question": question,
        },
        ensure_ascii=False,
    )


@pytest.mark.parametrize(
    ("goal", "suffix", "should_reference"),
    [
        ("在列表接口增加城市筛选，清空条件时恢复全部演示记录", "", True),
        ("在列表接口增加城市筛选，清空条件时恢复全部演示记录", "，排除已归档项", False),
        ("增加城市筛选", "", False),
    ],
)
def test_execution_material_references_only_exact_goals(
    goal: str, suffix: str, should_reference: bool
) -> None:
    document = {
        "goal": goal,
        "scope": "不改底层存储",
        "acceptance": "恢复后顺序一致",
        "reverse": "保留原字段",
        "counterexample": "城市名称为空",
        "conflict": "不改旧契约",
        "feasibility": "src/query.py Query.list",
    }
    task = {
        "title": goal + suffix,
        "role": "backend_developer",
        "priority": "P1",
        "acceptance": document["acceptance"],
        "dependsOn": [],
    }
    test = {**task, "title": "验证筛选", "role": "test_engineer", "dependsOn": [1]}
    state = TaskState.model_validate_json(
        json.dumps(
            {
                "decision": json.loads(_decision("execution", _BACKEND)),
                "document": {**document, "verdict": "ready", "questions": ""},
                "breakdown": {"tasks": [task, test], "dispatch": make_dispatch(1, 2, 0)},
                "dispatch_runs": [],
            }
        )
    )
    assert state.breakdown
    before = state.model_dump_json()
    material = project_material(state)
    assert material["document"] == document
    detail = material["task"]
    assert isinstance(detail, dict) and detail["acceptance_ref"] == "document.acceptance"
    if should_reference:
        assert detail["title_ref"] == "document.goal" and "title" not in detail
        assert json.dumps(material, ensure_ascii=False).count(goal) == 1
    else:
        assert detail["title"] == task["title"] and "title_ref" not in detail
    assert state.model_dump_json() == before


@pytest.mark.parametrize(
    ("intent", "roles", "expected"),
    [
        ("discussion", (("project_manager", "requirements"),), (Role.PROJECT_MANAGER,)),
        ("execution", (_BACKEND, _BACKEND), (Role.BACKEND_DEVELOPER, Role.TEST_ENGINEER)),
        (
            "execution",
            (_FRONTEND, _BACKEND),
            (Role.FRONTEND_DEVELOPER, Role.BACKEND_DEVELOPER, Role.TEST_ENGINEER),
        ),
        ("execution", (("test_engineer", "testing"),), (Role.TEST_ENGINEER,)),
        ("discussion", (("code_reviewer", "review"),), (Role.CODE_REVIEWER,)),
        ("discussion", (("pilot", "coordination"),), ()),
        ("execution", (_BACKEND, ("foreign-role", "testing")), ()),
        ("discussion", (("test_engineer", "review"),), ()),
    ],
)
def test_historical_decision_resolves_only_original_roles(
    intent: str, roles: tuple[tuple[str, str], ...], expected: tuple[Role, ...]
) -> None:
    historical = IntentDecision.model_validate_json(_decision(intent, *roles))
    assert match_roles(historical) == expected


def test_legacy_router_cannot_dispatch_a_historical_role() -> None:
    model = FakeListChatModel(responses=[_decision("execution", _BACKEND)])
    reply = get_router(model).route(
        "处理旧任务", role_models={Role.BACKEND_DEVELOPER: model}, allow_execution=True
    )
    assert reply.status == "unavailable" and reply.roles == ()
    assert model.i == 0
