"""用模拟模型走实际角色编排，验证 GP-001 的权限、交接和独立验证。"""

import json
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from langchain_core.messages import AIMessage

from backend.config import DevelopmentLogSettings, DevelopmentSettings
from backend.config.settings import LlmSettings
from workbench.agents import ROLE_REGISTRY, Role
from workbench.evaluation import gp_agent
from workbench.evaluation.gp_case import GP_LIMIT_TASK, GP_TASK
from workbench.evaluation.gp_scope import gp_trial
from workbench.evaluation.swe_dataset import Task
from workbench.logger import shutdown_llm_logging
from workbench.models.codex_model import CodexChatModel, evaluation_workspace
from workbench.tools.gp_workspace import GPTestFailure
from workbench.workflow.delivery import delivery_gap
from workbench.workflow.entry import get_development_task, run_development
from workbench.workflow.intent.task_state import ModelInputError

_CASES = gp_agent._Tests(
    legacy_expected="",
    normal=" ABC ",
    normal_expected="ABC",
    character="a",
    longest_valid=10,
    shortest_too_long=11,
    invalid_number=4,
)


def _reply(**fields: object) -> AIMessage:
    return AIMessage(
        content=json.dumps(fields, ensure_ascii=False),
        response_metadata=dict(model="gemma4:12b", done=True, done_reason="stop"),
        usage_metadata=dict(input_tokens=42, output_tokens=7, total_tokens=49),
    )


_LIMITS = gp_agent._LimitTests(minimum=1, old_max=40, first_new=41, new_max=52, first_invalid=53)


@pytest.mark.parametrize("case", [GP_TASK, GP_LIMIT_TASK], ids=["note", "limit"])
def test_gp_workflow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: Task) -> None:
    settings = DevelopmentSettings(
        enabled=True,
        allow_writes=True,
        standard_tools=True,
        logging=DevelopmentLogSettings(directory=tmp_path),
    )
    monkeypatch.setattr("backend.config._development", settings)
    monkeypatch.setattr("workbench.workflow.intent.intent_router._router", None)
    monkeypatch.setattr("workbench.workflow.entry._service", None)
    monkeypatch.setattr("workbench.agents.role_agents._agents", {})
    monkeypatch.setattr(
        "workbench.workflow.task_store._get_task_path", lambda: tmp_path / "tasks.db"
    )
    monkeypatch.setattr("workbench.workflow.entry.save_request_summary", Mock())
    monkeypatch.setattr(gp_agent, "resolve_codex_cli", lambda _: sys.executable)
    monkeypatch.delenv("JOBPILOT_CODEX_CHILD", raising=False)
    model = LlmSettings.model_validate(dict(model="gemma4:12b", base_url="http://127.0.0.1:11434"))
    monkeypatch.setattr(gp_agent, "get_local_llm", lambda: model)
    client = Mock(callbacks=None, verbose=False)
    work = Mock()
    work.read_source.return_value = "模拟模型"
    work.read_tests.return_value = "模拟样例"
    work.diff.return_value = "模拟补丁"
    work.verify.return_value = "2 passed"
    monkeypatch.setattr("workbench.evaluation.gp_scope.GPWorkspace", Mock(return_value=work))
    monkeypatch.setattr(
        "workbench.agents.role_agents.load_project_documents", lambda *a, **k: ["模拟规则"]
    )
    review = _reply(status="completed", message="核对模型和测试", defects=[])
    client.invoke.side_effect = [
        _reply(
            intent="execution",
            summary="修改模型并测试",
            question=None,
            targets=[
                dict(role=r.value, capability=ROLE_REGISTRY[r].capability, optional=False)
                for r in (Role.BACKEND_DEVELOPER, Role.TEST_ENGINEER)
            ],
        ),
        _reply(
            verdict="ready",
            goal="校验重试",
            scope="答卷模型",
            questions="",
            reverse="无需迁移",
            counterexample="拒绝无效编号",
            conflict="保留旧值",
            feasibility="可扩展已有模型",
            acceptance=[dict(kind=k, when=k, expected="校验字段") for k in ("normal", "failure")],
            single_delivery=None,
        ),
        _reply(
            development_title="开发",
            development_acceptance="拒绝越界",
            test_title="测试",
            test_acceptance="覆盖边界",
            priority="P1",
            difficulty="L2",
            risk="low",
            reason="仅改模型",
            effort="low",
        ),
        _reply(
            **({"field": "字段"} if case == GP_TASK else {"max_length": 52}),
            change="新增校验",
            reuse_reason="复用 Run",
            root_cause=None,
        ),
        _reply(**(_CASES if case == GP_TASK else _LIMITS).model_dump()),
        review,
        review,
    ]
    try:
        with (
            patch("backend.llm.ollama_client.create_ollama", return_value=client),
            patch.object(
                CodexChatModel, "_generate", side_effect=AssertionError("禁止回退")
            ) as remote,
            evaluation_workspace(model.require_ollama()) as root,
            gp_trial(root, "gemma", case),
        ):
            reply = run_development(case.prompt, agent="gemma", execute=True)
            assert reply.status == "routed", reply.message
            assert reply.request_id
            task = get_development_task(reply.request_id)
            assert task and task.is_evaluation and delivery_gap(task.state) is None
            assert [r.phase for r in task.state.dispatch_runs] == [
                "document",
                "breakdown",
                "task",
                "test",
                "review",
            ]
            targets = client.invoke.call_args_list[0].kwargs["format"]["properties"]["targets"]
            assert {item["properties"]["role"]["const"] for item in targets["items"]["anyOf"]} == {
                "backend_developer",
                "test_engineer",
            }
            assert work.verify.call_count == 2
            if case == GP_TASK:
                work.apply_additions.assert_called_once_with("字段", _CASES.lines())
                work.apply_limit.assert_not_called()
            else:
                work.apply_limit.assert_called_once_with(52, _LIMITS.lines())
                work.apply_additions.assert_not_called()
            remote.assert_not_called()
    finally:
        shutdown_llm_logging()


def test_unbound_model_cannot_act() -> None:
    with pytest.raises(ModelInputError):
        gp_agent.run_gp_role(
            DevelopmentSettings(enabled=True, allow_writes=True, standard_tools=True),
            Role.BACKEND_DEVELOPER,
            "b" * 32,
            [],
        )


def test_self_check_cannot_ignore_failure() -> None:
    work = Mock()
    work.verify.side_effect = GPTestFailure("1 failed")
    change = gp_agent._Change(
        field="字段",
        change="增加校验",
        reuse_reason="复用 Run",
        root_cause=None,
    )
    tests = _CASES
    result = gp_agent._develop(work, "", False, lambda _: (change, tests))
    assert result.status == "failed" and not result.handoff
    work.verify.assert_called_once()
    work.verify.side_effect = RuntimeError("结果未知")
    with pytest.raises(RuntimeError, match="结果未知"):
        gp_agent._develop(work, "", False, lambda _: (change, tests))


def test_known_rejection_returns_feedback_and_rechecks() -> None:
    work = Mock()
    work.apply_additions.side_effect = [ValueError("tests 第2行 缩进"), None]
    work.verify.return_value = "2 passed"
    first = gp_agent._Change(
        field="field",
        change="补充校验",
        reuse_reason="继承类型",
        root_cause=None,
    )
    tests = _CASES
    propose = Mock(
        side_effect=[(first, tests), (first, tests.model_copy(update={"normal": "new"}))]
    )
    result = gp_agent._develop(work, "公开代码", False, propose)
    assert result.status == "completed" and result.handoff and result.handoff.passed
    assert "tests 第2行 缩进" in propose.call_args.args[0]
    work.verify.assert_called_once()


def test_cases_treat_values_as_literals_and_keep_expected_boundaries() -> None:
    import ast

    data = _CASES.model_copy(update={"normal": "x')\nraise Exception('unexpected'"})
    code = "\n".join(data.lines())
    functions = [x.name for x in ast.parse(code).body if isinstance(x, ast.FunctionDef)]
    assert functions == [
        "test_legacy_default",
        "test_normalize_note",
        "test_serialize_note",
        "test_json_round_trip",
        "test_boundary",
        "test_invalid",
    ]
    assert "'a' * 10" in code and "'a' * 11" in code
    assert repr(data.normal) in code
