"""工作台强制本机选材的边界、实际交付和合成评测计分。"""

import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from backend.config import DevelopmentLogSettings
from workbench.agents.handoff_summary import compact_handoff
from workbench.evaluation.material_eval import _evaluate, _retained, material_cases
from workbench.logger import configure_llm_logging, shutdown_llm_logging
from workbench.models.material_selection import material_stages, select_material, use_gemma_material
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
        assert MonitorEvent.model_validate_json(line).status == "failed"
    finally:
        shutdown_llm_logging()


def test_synthetic_grading_requires_calls_and_facts(tmp_path: Path) -> None:
    log = tmp_path / "llm.jsonl"
    configure_llm_logging(DevelopmentLogSettings(directory=tmp_path))
    cases = list(material_cases())
    try:
        with patch(_MODEL, side_effect=["[]", "[]", "[1]", "[3]"]) as model:
            results = [_evaluate(case, log) for case in cases]
        assert len(results) == 8 and model.call_count == 4
        assert all(row["status"] == "passed" for row in results), results
        for case in cases:
            assert not _retained(case, "")
        for line in log.read_text("utf8").splitlines():
            MonitorEvent.model_validate_json(line)
    finally:
        shutdown_llm_logging()
