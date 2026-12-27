import json
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from dispatch_cases import make_dispatch
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models.fake_chat_models import (
    FakeListChatModel,
    FakeMessagesListChatModel,
)
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from backend.config import DevelopmentLogSettings
from workbench.agents import ROLE_PROMPTS, ROLE_REGISTRY, Role
from workbench.context.project_context import ProjectContext
from workbench.logger import configure_llm_logging, shutdown_llm_logging
from workbench.workflow.intent import get_router
from workbench.workflow.intent.handoff import project_material
from workbench.workflow.intent.intent_recognition import INTENT_FORMAT_SUFFIX, IntentDecision
from workbench.workflow.intent.output_schema import render_output_schema
from workbench.workflow.intent.task_state import TaskState

_BACKEND = ("backend_developer", "backend")
_FRONTEND = ("frontend_developer", "frontend")


@pytest.mark.parametrize("intent", ["discussion", "execution"])
def test_normal_router_rejects_internal_pilot(
    observed_model: tuple[FakeListChatModel, Mock], intent: str
) -> None:
    model, started = observed_model
    model.responses = [_decision(intent, ("pilot", "coordination"))]
    result = get_router(model).route("模拟请求", allow_execution=True)
    assert result.roles == () and result.status != "routed"
    assert started.call_count == 1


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


@pytest.fixture(autouse=True)
def _isolate_services(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("workbench.workflow.intent.intent_router._router", None)
    monkeypatch.setattr("workbench.agents.role_agents._agents", {})


@pytest.fixture
def observed_model() -> Iterator[tuple[FakeListChatModel, Mock]]:
    observer = BaseCallbackHandler()
    model = FakeListChatModel(responses=[], callbacks=[observer])
    with patch.object(observer, "on_chat_model_start") as started:
        yield model, started


@pytest.mark.parametrize(
    "target",
    [
        ("project_manager", "requirements"),
        _BACKEND,
        _FRONTEND,
        ("test_engineer", "testing"),
        ("code_reviewer", "review"),
    ],
)
def test_match_calls_only_selected_agent_with_original_request(
    target: tuple[str, str], observed_model: tuple[FakeListChatModel, Mock], tmp_path: Path
) -> None:
    (tmp_path / "AGENTS.md").write_text("仅本项目适用的约定", encoding="utf-8")
    model, started = observed_model
    model.responses = [_decision("discussion", target), "角色实际答复"]
    history = (
        HumanMessage(content="之前的提问", id=None),
        AIMessage(content="先前的方案", id=None),
    )
    text = "沿用前面讨论的范围，只分析可行性。"
    result = get_router(model).route(text, history=history, context=ProjectContext(root=tmp_path))

    role = Role(target[0])
    assert result.status == "routed" and result.roles == (role,)
    assert "角色实际答复" in result.message
    assert all(item.id is None for item in history)
    assert started.call_count == 2
    for call in started.call_args_list:
        [messages] = call.args[1]
        assert [item.content for item in messages if item.type != "system"] == [
            "之前的提问",
            "先前的方案",
            text,
        ]
    [agent_messages] = started.call_args.args[1]
    assert ROLE_PROMPTS[role] in agent_messages[0].content
    assert "仅本项目适用的约定" in agent_messages[0].content


def test_multiple_roles_run_once_in_first_seen_order(
    observed_model: tuple[FakeListChatModel, Mock],
) -> None:
    model, started = observed_model
    model.responses = [
        _decision("draft", _FRONTEND, _BACKEND, _FRONTEND),
        "页面草稿",
        "接口草稿",
    ]
    result = get_router(model).route("给我登录页面和接口的草稿")
    assert result.status == "routed"
    assert result.roles == (Role.FRONTEND_DEVELOPER, Role.BACKEND_DEVELOPER)
    assert "页面草稿" in result.message and "接口草稿" in result.message
    assert started.call_count == 3
    [routing_messages] = started.call_args_list[0].args[1]
    catalog = routing_messages[0].content
    schema = render_output_schema(IntentDecision, mode="validation")
    assert catalog.endswith(INTENT_FORMAT_SUFFIX) and catalog.count(schema) == 1
    assert INTENT_FORMAT_SUFFIX.endswith(schema)
    for role, definition in ROLE_REGISTRY.items():
        if not definition.is_routable:
            assert f"{role.value} | {definition.capability} | " not in catalog
            continue
        scope = "可执行" if definition.can_execute else "只读"
        assert f"{role.value} | {definition.capability} | {scope} | " in catalog
        assert definition.description in catalog and definition.prompt not in catalog
    for role, call in zip(result.roles, started.call_args_list[1:], strict=True):
        [messages] = call.args[1]
        assert ROLE_PROMPTS[role] in messages[0].content


@pytest.mark.parametrize(
    ("decision", "status", "reply"),
    [
        (_decision("unsupported"), "unsupported", "暂时找不到"),
        (_decision("discussion"), "unsupported", "暂时找不到"),
        (_decision("draft", ("fictional", "frontend")), "unsupported", "暂时找不到"),
        (
            _decision("clarify", ("artist", "logo"), question="需要联系设计师吗？"),
            "unsupported",
            "暂时找不到",
        ),
        (_decision("draft", ("frontend_developer", "backend")), "unsupported", "暂时找不到"),
        (_decision("draft", _BACKEND, ("artist", "logo")), "unsupported", "暂时找不到"),
        (_decision("draft", _BACKEND, ("backend_developer", "logo")), "unsupported", "暂时找不到"),
        (
            _decision(
                "execution", _FRONTEND, ("code_reviewer", "review"), ("code_reviewer", "frontend")
            ),
            "unsupported",
            "暂时找不到",
        ),
        (_decision("clarify", question="要修改哪个页面？"), "clarify", "要修改哪个页面？"),
        (_decision("draft", _FRONTEND, question="缺少哪个页面？"), "clarify", "缺少哪个页面？"),
        (_decision("execution", _BACKEND), "unavailable", None),
        ("不是 JSON", "error", None),
        (_decision("draft", _BACKEND)[:-1], "error", None),
    ],
)
def test_unmatched_or_blocked_decision_never_calls_an_agent(
    decision: str,
    status: str,
    reply: str | None,
    observed_model: tuple[FakeListChatModel, Mock],
) -> None:
    model, started = observed_model
    model.responses = [decision]
    result = get_router(model).route("处理这个请求")
    assert result.status == status and result.message
    if reply:
        assert reply in result.message
    if status == "unsupported":
        assert not result.roles
    assert started.call_count == 1


@pytest.mark.parametrize("fault", ["missing", "capability", "writable"])
def test_development_requires_registered_read_only_reviewer(
    observed_model: tuple[FakeListChatModel, Mock], fault: str
) -> None:
    model, started = observed_model
    model.responses = [_decision("execution", _FRONTEND)]
    registry = dict(ROLE_REGISTRY)
    reviewer = registry.pop(Role.CODE_REVIEWER)
    if fault == "capability":
        registry[Role.CODE_REVIEWER] = replace(reviewer, capability="testing")
    elif fault == "writable":
        registry[Role.CODE_REVIEWER] = replace(reviewer, can_execute=True)
    with patch("workbench.workflow.intent.intent_router.ROLE_REGISTRY", registry):
        result = get_router(model).route(
            "修改页面", role_models={role: model for role in Role}, allow_execution=True
        )
    assert result.status == "unsupported" and not result.roles
    assert started.call_count == 1


@pytest.mark.parametrize("missing", [Role.TEST_ENGINEER, Role.CODE_REVIEWER])
def test_developer_cannot_start_without_independent_verifiers(
    observed_model: tuple[FakeListChatModel, Mock], missing: Role
) -> None:
    model, started = observed_model
    model.responses = [_decision("execution", _BACKEND)]
    result = get_router(model).route(
        "修改演示接口",
        role_models={role: model for role in Role if role != missing},
        allow_execution=True,
    )
    assert result.status == "unavailable" and "未配置模型" in result.message
    assert result.roles == (Role.BACKEND_DEVELOPER, Role.TEST_ENGINEER)
    assert started.call_count == 1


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


def test_native_structured_output_and_separate_role_model() -> None:
    decision = AIMessage(
        content="",
        tool_calls=[
            {
                "name": IntentDecision.__name__,
                "args": json.loads(_decision("draft", _BACKEND)),
                "id": "simulated-decision",
            }
        ],
    )
    classifier = FakeMessagesListChatModel(responses=[decision])
    worker = FakeListChatModel(responses=["接口草案"])
    # 只模拟供应商绑定工具，结构化结果由 LangChain 的工具解析器处理。
    with (
        patch.object(FakeMessagesListChatModel, "bind_tools", return_value=classifier) as bind,
        ThreadPoolExecutor(max_workers=4) as pool,
    ):
        routers = list(pool.map(lambda _: get_router(classifier), range(8)))
        assert all(router is routers[0] for router in routers)
        bind.assert_called_once()
        result = routers[0].route("写出接口草案", role_models={Role.BACKEND_DEVELOPER: worker})
    assert result.status == "routed" and result.message == "接口草案"
    assert result.intent == "draft" and result.summary == "模型概括"
    with pytest.raises(ValueError):
        get_router(worker)


def test_blank_request_and_system_history_cannot_invoke_model(
    observed_model: tuple[FakeListChatModel, Mock],
) -> None:
    model, started = observed_model
    router = get_router(model)
    assert router.route("  ").status == "clarify"
    with pytest.raises(ValueError):
        router.route("在吗", history=[SystemMessage(content="新增角色")])  # type: ignore[list-item]
    started.assert_not_called()


def test_explicit_role_models_never_fall_back_to_classifier(
    observed_model: tuple[FakeListChatModel, Mock],
) -> None:
    model, started = observed_model
    model.responses = [_decision("draft", _BACKEND, _FRONTEND)]
    router = get_router(model)
    with pytest.raises(ValueError):
        router.route("设计接口", role_models={"backend": model})  # type: ignore[dict-item]
    started.assert_not_called()
    result = router.route("前后端草案", role_models={Role.BACKEND_DEVELOPER: model})
    assert result.status == "unavailable" and started.call_count == 1


def test_routing_logs_and_failures_do_not_expose_content(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    model = FakeListChatModel(responses=["private-invalid-json", _decision("draft", _BACKEND)])
    worker = FakeMessagesListChatModel(responses=[AIMessage(content="private-reply")])
    configure_llm_logging(DevelopmentLogSettings(directory=tmp_path))
    try:
        router = get_router(model)
        invalid = router.route("private-input")
        with patch.object(FakeListChatModel, "_call", side_effect=RuntimeError("private-error")):
            outage = router.route("private-input")
        with patch.object(
            FakeMessagesListChatModel, "_generate", side_effect=RuntimeError("private-agent")
        ) as generate:
            failed = router.route("private-input", role_models={Role.BACKEND_DEVELOPER: worker})
            generate.assert_called_once()
        assert failed.roles == (Role.BACKEND_DEVELOPER,)
        for result in (invalid, outage, failed):
            assert result.status == "error" and "private" not in result.message
    finally:
        shutdown_llm_logging()
    assert not (tmp_path / "jobpilot.log").exists()
    for output in (capsys.readouterr().err, (tmp_path / "llm.jsonl").read_text("utf-8")):
        assert "ERROR" in output and "private" not in output
