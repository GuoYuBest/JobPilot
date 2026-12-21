"""工作台强制本机选材的边界、实际交付和合成评测计分。"""

import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from test_capture_material import _answer

from backend.config import DevelopmentLogSettings
from backend.config.settings import CaptureSettings
from workbench.agents.handoff_summary import compact_handoff
from workbench.capture import decisions, sample_store
from workbench.capture.session import capture_request, development_cli
from workbench.evaluation.material_eval import (
    _evaluate,
    _fact_retention,
    _line_hits,
    _retained,
    material_cases,
)
from workbench.logger import configure_llm_logging, request_context, shutdown_llm_logging
from workbench.models import query_features
from workbench.models.material_selection import (
    MaterialKind,
    material_stages,
    select_material,
    use_gemma_material,
)
from workbench.monitor.backend.monitor_events import MonitorEvent
from workbench.workflow.intent.task_state import (
    MonitoringInterruptedError,
    TaskCancelledError,
    UnconfirmedResultError,
)

_MODEL = "workbench.models.query_features._invoke_gemma"


def test_policy_is_scoped_and_cancellation_interrupts_selection() -> None:
    assert not material_stages().g
    with use_gemma_material(True), patch(_MODEL, return_value="[1]") as model:
        with use_gemma_material(False):
            assert not material_stages().g
        assert material_stages().g
        with pytest.raises(TaskCancelledError):
            select_material("diff", ["data"], Mock(side_effect=TaskCancelledError))
        model.assert_not_called()
        with pytest.raises(TaskCancelledError):
            select_material("read", ["data"], Mock(side_effect=[None, TaskCancelledError]))
        model.assert_called_once()
    assert not material_stages().g


@pytest.mark.parametrize("raw", ["[0]", "[2]", "[1,1]", "[true]", '["1"]', "[1.0]", "{", "[1"])
def test_invalid_selection_never_falls_back(raw: str) -> None:
    guard = Mock()
    with patch(_MODEL, return_value=raw) as model, pytest.raises(UnconfirmedResultError):
        select_material("test", ["target"], guard)
    assert guard.call_count == 2 and model.call_count == 1


def test_handoff_protects_originals_and_references() -> None:
    material: dict[str, object] = {
        "document": {
            "goal": "goal",
            "acceptance": "accept",
            "feasibility": "已有方案。过程记录。禁止提交。",
        },
        "dependencies": [
            {"id": 1, "change": "引用原文。", "verification": "失败"},
            {"id": 2, "change_ref": "T1.change"},
            {"id": 3, "change": "可删背景。未核实。", "verification": "已通过"},
        ],
        "repair_history": [{"fix": {"change": "无权限。", "root_cause": "root"}}],
        "defects": [{"problem": "problem"}],
    }
    with patch(_MODEL, return_value="[1]") as model:
        with pytest.raises(MonitoringInterruptedError):
            compact_handoff(material, "-")
        model.assert_not_called()
        with patch("workbench.agents.handoff_summary._guard_handoff"):
            result = json.loads(compact_handoff(material, "demo"))
    original = json.loads(json.dumps(material))
    assert original["document"]["feasibility"] == "已有方案。过程记录。禁止提交。"
    original["document"]["feasibility"] = "已有方案。…禁止提交。"
    original["dependencies"][2]["change"] = "…未核实。"
    assert result == original
    assert json.loads(model.call_args.args[1])["candidates"] == {
        "1": "feasibility 已有方案。",
        "2": "feasibility 过程记录。",
        "3": "change 可删背景。",
    }


def test_material_errors_and_credentials_never_enter_logs(tmp_path: Path) -> None:
    configure_llm_logging(DevelopmentLogSettings(directory=tmp_path))
    try:
        with patch(_MODEL, side_effect=TimeoutError("private-error")) as model:
            with pytest.raises(UnconfirmedResultError) as error:
                select_material("read", ["password=private-value\nprivate-line"], Mock())
        assert "private-value" not in model.call_args.args[1]
        assert "private-error" not in str(error.value)
        line = (tmp_path / "llm.jsonl").read_text("utf8")
        assert "private-" not in line
        event = MonitorEvent.model_validate_json(line)
        assert event.status == "failed" and event.failure_reason == "调用前检查失败"
    finally:
        shutdown_llm_logging()


@pytest.mark.parametrize(
    ("kind", "reply", "reason"),
    [
        ("read", "private-bad-json", "JSON 格式错误"),
        ("read", "[0]", "编号越界"),
        ("diff", "[2]", "编号越界"),
        ("test", "[1,1]", "编号重复"),
        ("handoff", "[true]", "输出不符合约束"),
        ("read", None, "模型调用未取得响应"),
        ("read", "  ", "空白答复"),
        ("read", "[]", None),
    ],
)
@pytest.mark.parametrize("excluded", [True, False])
def test_material_diagnostics_without_sample_capture(
    tmp_path: Path, kind: MaterialKind, reply: str | None, reason: str | None, excluded: bool
) -> None:
    # 模拟评测排除或日常停采。两种情况都不得转存任何模型消息。
    request = "d" * 32
    configure_llm_logging(DevelopmentLogSettings(directory=tmp_path))
    try:
        with (
            request_context(request),
            development_cli(),
            capture_request(
                CaptureSettings(enabled=excluded), request, resume=False, excluded=excluded
            ) as scope,
            patch.object(sample_store, "open_samples") as store,
            patch.object(decisions, "convert_to_openai_messages") as convert,
            patch.object(query_features, "_open_client") as client,
        ):
            assert scope is None
            invoke = client.return_value.__enter__.return_value.invoke
            if reply is None:
                invoke.side_effect = TimeoutError("private-error")
            else:
                invoke.return_value = _answer(reply)
            if reason:
                with pytest.raises(UnconfirmedResultError):
                    select_material(kind, ["private-candidate"], Mock())
            else:
                assert select_material(kind, ["private-candidate"], Mock()) == ()
            invoke.assert_called_once()
            convert.assert_not_called()
            store.assert_not_called()
    finally:
        shutdown_llm_logging()
    [line] = (tmp_path / "llm.jsonl").read_text("utf8").splitlines()
    assert "private" not in line
    event = MonitorEvent.model_validate_json(line)
    assert event.request_id == request and event.event == f"material.{kind}"
    assert event.failure_reason == reason
    assert event.status == ("failed" if reason else "completed")
    assert event.gemma_tokens == (15 if reply is not None else None)


def test_disabled_decision_retains_no_input_schema_or_reply() -> None:
    def invoke() -> None:
        decisions.invoking([], {"private": True})
        decisions.received(_answer("private"))

    with decisions.decision("g", ["private"]) as item:
        decisions.isolated(invoke)
        decisions.isolated(decisions.check, "schema")
    assert item.key is None and item.progress.reason == "response"
    assert not item.progress.messages and item.progress.schema is None


def test_synthetic_grading_requires_calls_and_facts(tmp_path: Path) -> None:
    log = tmp_path / "llm.jsonl"
    configure_llm_logging(DevelopmentLogSettings(directory=tmp_path))
    cases = list(material_cases())
    try:
        with patch(_MODEL, side_effect=["[1]", "[1]", "[1]", "[3]"]) as model:
            results = [_evaluate(case, log) for case in cases]
        assert len(results) == 8 and model.call_count == 4
        assert all(row["status"] == "passed" for row in results), results
        summary = _fact_retention(cases, results)
        assert summary["total"] == {
            "labeled_cases": 2,
            "measured_cases": 2,
            "expected_facts": 12,
            "measured_facts": 12,
            "retained_facts": 12,
            "rate": 1,
        }
        for case in cases:
            assert not _retained(case, "")
        for line in log.read_text("utf8").splitlines():
            MonitorEvent.model_validate_json(line)
    finally:
        shutdown_llm_logging()


def test_dropping_optional_gold_lines_is_measured_even_when_grading_fails(tmp_path: Path) -> None:
    configure_llm_logging(DevelopmentLogSettings(directory=tmp_path))
    cases = list(material_cases())[:4]
    try:
        with patch(_MODEL, return_value="[]") as model:
            results = [_evaluate(case, tmp_path / "llm.jsonl") for case in cases]
        assert model.call_count == 2
        assert [r["status"] for r in results] == ["failed", "passed", "failed", "passed"]
        summary = _fact_retention(cases, results)
        assert summary["read"]["rate"] == 4 / 5
        assert summary["diff"]["rate"] == 6 / 7
        assert summary["total"]["rate"] == 10 / 12
    finally:
        shutdown_llm_logging()


def test_fact_matching_ignores_markers_and_requires_complete_lines_and_multiplicity() -> None:
    case = next(material_cases())
    assert _line_hits(case, case.text) == 5 and not _retained(case, case.text)
    repeated = replace(case, text="same\nsame\nother", facts=("same", "same", "other"))
    assert _line_hits(repeated, "same\nother\nother") == 2
    assert _line_hits(repeated, "same_more\n same\nother ") == 0
    with pytest.raises(ValueError, match="金标行"):
        _line_hits(replace(repeated, text="same\nother"), "same\nsame\nother")


def test_retention_coverage_excludes_missing_or_unshortened_results(tmp_path: Path) -> None:
    configure_llm_logging(DevelopmentLogSettings(directory=tmp_path))
    read, _, diff = list(material_cases())[:3]
    log = tmp_path / "llm.jsonl"
    try:
        with patch("workbench.evaluation.material_eval._run_case", return_value=read.text):
            unchanged = _evaluate(read, log)
        with patch(_MODEL, side_effect=TimeoutError):
            missing = _evaluate(diff, log)
        empty = _fact_retention([read, diff], [unchanged, missing])
        assert empty["total"]["measured_cases"] == 0 and empty["total"]["rate"] is None
        with patch(_MODEL, return_value="[1]"):
            partial = _fact_retention([read, diff], [_evaluate(read, log), missing])
        assert partial["total"]["measured_facts"] == 5
        assert partial["total"]["expected_facts"] == 12
        assert partial["diff"]["rate"] is None
    finally:
        shutdown_llm_logging()
