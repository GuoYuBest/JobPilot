"""用模拟模型走实际角色编排，验证 GP 的权限、交接和独立验证。"""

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
from workbench.evaluation.gp_boundaries import LimitSuite
from workbench.evaluation.gp_case import GP_LIMIT_TASK, GP_TASK
from workbench.evaluation.gp_scope import gp_trial, limit_scope
from workbench.evaluation.swe_dataset import Task
from workbench.logger import shutdown_llm_logging
from workbench.models.codex_model import CodexChatModel
from workbench.models.codex_workspace import evaluation_workspace
from workbench.tools.gp_workspace import GPTestFailure
from workbench.workflow.delivery import delivery_gap
from workbench.workflow.entry import get_development_task, run_development
from workbench.workflow.intent.intent_recognition import INTENT_FORMAT_SUFFIX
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


_LIMITS = LimitSuite.model_validate(
    {
        "cases": [
            dict(kind=k, value=n, expect=e)
            for k, n, e in [
                *(("text", n, "keep") for n in (1, 8, 40, 41, 64)),
                ("text", 65, "reject"),
                ("padded", 64, "trim"),
                ("blank", 3, "reject"),
                ("missing", 0, "reject"),
                ("null", 0, "reject"),
                ("number", 9, "reject"),
            ]
        ]
    }
)
_PATH = GP_LIMIT_TASK.production_paths[0]
_BEFORE = "sdk_version: str = Field(min_length=1, max_length=40)"
_AFTER = _BEFORE.replace("40", "64")


@pytest.mark.parametrize(
    ("case", "repair", "blocked", "assist"),
    [
        (GP_TASK, False, False, False),
        (GP_LIMIT_TASK, False, False, False),
        (GP_LIMIT_TASK, True, False, False),
        (GP_LIMIT_TASK, False, True, False),
        (GP_LIMIT_TASK, False, False, True),
    ],
)
def test_gp_workflow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: Task,
    repair: bool,
    blocked: bool,
    assist: bool,
) -> None:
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
    work.limit_catalog.return_value = "\n".join(
        [_PATH + "  Run", "b.py  B", "c.py  C", "d.py  D", "e.py  E", "f.py  F"]
    )
    work.read_limit.return_value = _BEFORE
    work.verify_limit.return_value = "23 passed"
    work.diff.return_value = "模拟补丁"
    work.verify.return_value = "2 passed"
    monkeypatch.setattr("workbench.evaluation.gp_scope.GPWorkspace", Mock(return_value=work))
    monkeypatch.setattr(
        "workbench.agents.role_agents.load_project_documents", lambda *a, **k: ["模拟规则"]
    )
    review = _reply(status="completed", message="核对模型和测试", defects=[])
    answers = [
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
    ]
    details = dict(change="新增校验", reuse_reason="复用 Run", root_cause=None)
    if case == GP_TASK:
        answers.extend(
            [_reply(field="字段", **details), _reply(**_CASES.model_dump()), review, review]
        )
    else:
        select = _reply(group="ABEF")
        work.verified_catalog.side_effect = [
            None,
            work.limit_catalog.return_value,
            work.limit_catalog.return_value,
        ]
        answers.insert(1, select)
        proposal = dict(path=_PATH, before=_BEFORE, after=_AFTER, **details)
        good = _reply(**_LIMITS.model_dump())
        if repair:
            duplicate = _LIMITS.model_dump()
            duplicate["cases"][3]["value"] = 64
            answers.extend(
                [
                    select,
                    _reply(**proposal),
                    _reply(**duplicate),
                    good,
                    _reply(
                        status="defects",
                        message="用例漏测",
                        defects=[
                            dict(
                                task_id=1, problem="边界遗漏", evidence="第4项与第5项都是64，遗漏41"
                            )
                        ],
                    ),
                ]
            )
            proposal["root_cause"] = "首个新增值误选为最大值"
        answers.extend(
            [
                select,
                _reply(**proposal),
                good,
                good,
                review,
                review,
                _reply(a="coverage", b="ok", c="limit"),
            ]
        )
    if assist:
        wrong = _LIMITS.model_dump()
        wrong["cases"][6]["expect"] = "reject"
        answers[-5] = answers[-4] = _reply(**wrong)
        work.verify.side_effect = [
            GPTestFailure("1 failed, 11 passed\ntests/test_gp_run.py::test_sdk_7_padded_64"),
            "12 passed",
        ]
    if blocked:
        answers[-2:] = [_reply(status="blocked", message="没有核实复测结果", defects=[])]
    client.invoke.side_effect = answers
    try:
        with (
            patch("backend.llm.ollama_client.create_ollama", return_value=client),
            patch.object(
                CodexChatModel, "_generate", side_effect=AssertionError("禁止回退")
            ) as remote,
            evaluation_workspace(model.require_ollama()) as root,
            gp_trial(root, "gemma", case, assist_padding=assist),
        ):
            reply = run_development(case.prompt, agent="gemma", execute=True)
            if blocked:
                assert reply.request_id and reply.status != "routed"
                assert client.invoke.call_count == len(answers)
                assert limit_scope(reply.request_id).diagnostics.review_clean is None
                return
            assert reply.status == "routed", reply.message
            assert reply.request_id
            task = get_development_task(reply.request_id)
            assert task and task.is_evaluation and delivery_gap(task.state) is None
            assert task.state.document and task.state.document.case_ids == (1, 2)
            assert task.state.breakdown and [
                item.case_ids for item in task.state.breakdown.tasks
            ] == [
                (1, 2),
                (1, 2),
            ]
            assert all(run.proof is None for run in task.state.dispatch_runs)
            assert [r.phase for r in task.state.dispatch_runs] == [
                "document",
                "breakdown",
                "task",
                "test",
                *(["repair", "test"] if repair else []),
                "review",
            ]
            targets = client.invoke.call_args_list[0].kwargs["format"]["properties"]["targets"]
            assert INTENT_FORMAT_SUFFIX not in client.invoke.call_args_list[0].args[0][0].text
            assert {item["properties"]["role"]["const"] for item in targets["items"]["anyOf"]} == {
                "backend_developer",
                "test_engineer",
            }
            assert work.verify.call_count == (2 if case == GP_TASK or repair or assist else 1)
            if case == GP_TASK:
                work.apply_additions.assert_called_once_with("字段", _CASES.lines())
                work.apply_limit_patch.assert_not_called()
            else:
                work.apply_limit_patch.assert_called_with(_PATH, _BEFORE, _AFTER, _LIMITS.lines())
                work.verify_limit.assert_called_with(_LIMITS.lines())
                assert work.verify_limit.call_count == 1 + int(repair)
                assert task.state.repair_rounds == int(repair)
                stats = limit_scope(reply.request_id).diagnostics
                cost = limit_scope(reply.request_id).cost
                assert cost.catalogs == 1 and cost.catalog_reuses == 1 + int(repair)
                assert cost.reads == 8 + 4 * int(repair)
                assert cost.cross_role_reads == cost.repeated_reads == cost.reads - 4
                assert len(cost.turns) == len(answers) == (16 if repair else 11)
                assert sum(t.input_tokens for t in cost.turns) == len(answers) * 42
                assert cost.tool_failures == int(assist)
                assert stats.first_gaps == (2 if repair or assist else 0)
                assert stats.developer_padding_fixes == (1 if assist else None)
                assert stats.tester_padding_fixes == (1 if assist else None)
                if assist:
                    assert work.apply_limit_patch.call_count == 2
                    assert (
                        work.apply_limit_patch.call_args_list[0].args[-1]
                        == LimitSuite.model_validate(wrong).lines()
                    )
                assert stats.final_gaps == 0 and stats.independent_cases == 11
                assert stats.review_duplicate and stats.review_limit and stats.review_clean
                assert stats.manager_files == stats.developer_files == 4
                assert stats.manager_sources == stats.developer_sources == 1
                work.read_limit.assert_called_with([_PATH, "b.py", "e.py", "f.py"])
                work.read_source.assert_not_called()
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


def test_selection_has_only_distinct_combinations() -> None:
    values = gp_agent._Selection.model_json_schema()["properties"]["group"]["enum"]
    assert len(set(values)) == 15
    assert all(len(set(item)) == 4 and len(item) == 4 for item in values)
    for invalid in ("AABC", "ABCG", "ABC", "../x"):
        with pytest.raises(ModelInputError):
            gp_agent._Selection(group=invalid).select_paths({})


@pytest.mark.parametrize("wrong", ["reject", "keep"])
def test_padded_failure_feedback_keeps_actual_assertion(
    wrong: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from workbench.evaluation.gp_diagnostics import LimitDiagnostics

    scope = Mock(diagnostics=LimitDiagnostics())
    monkeypatch.setattr(gp_agent, "limit_scope", lambda _: scope)
    work = Mock()
    work.verify.side_effect = [
        GPTestFailure("1 failed, 11 passed\ntest_sdk_7_padded_64"),
        "12 passed",
    ]
    change = gp_agent._LimitChange(
        path=_PATH,
        before=_BEFORE,
        after=_AFTER,
        change="调整长度",
        reuse_reason="保留校验",
        root_cause=None,
    )
    raw = _LIMITS.model_dump()
    raw["cases"][6]["expect"] = wrong
    failed = LimitSuite.model_validate(raw)
    propose = Mock(side_effect=[(change, failed), (change, _LIMITS)])
    result = gp_agent._develop(work, "初版", False, propose, GP_LIMIT_TASK, "a" * 32)
    assert result.status == "completed"
    assert work.apply_limit_patch.call_args_list[0].args[-1] == failed.lines()
    assert work.apply_limit_patch.call_args_list[1].args[-1] == _LIMITS.lines()
    assert (
        f"第7项 padded(64) 预期 {wrong} 与题面不符（原长 66，去空白后 64）"
        in propose.call_args.args[0]
    )
    assert scope.diagnostics.first_gaps == 2 and scope.diagnostics.final_gaps == 0
