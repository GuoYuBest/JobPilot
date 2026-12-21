"""用模拟开发回执和冻结测试目录核对 JP 检索、送达、采纳与归档。"""

import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import test_development as dev
from fastapi.testclient import TestClient
from test_development import cli as cli
from test_swe_api import _HEADERS, _ORIGIN, _benefit_round
from test_swe_api import benefit_pair as benefit_pair

from workbench.agents import Role
from workbench.evaluation import swe_eval, swe_trial
from workbench.evaluation.swe_archive import read_trial_receipt
from workbench.evaluation.swe_dataset import TASKS
from workbench.evaluation.trial_metrics import RoleMetrics, TrialMetrics
from workbench.knowledge import trial
from workbench.models.codex_workspace import evaluation_workspace
from workbench.monitor.backend.monitor_api import create_app
from workbench.monitor.backend.swe_api import (
    REPORT_NAME,
    SWE_HISTORY_PATH,
    SWE_PATH,
    Outcome,
    SweReport,
    attach_assistance,
)


def test_learning_forbidden_on_continuation(tmp_path: Path) -> None:
    first = swe_trial.TrialReceipt(
        status="blocked",
        elapsed_ms=1,
        input_tokens=None,
        output_tokens=None,
        fixed=None,
        retained=None,
        reason="等待授权",
        request_id="a" * 32,
    )
    (tmp_path / "receipt.json").write_text(first.model_dump_json(), encoding="utf8")
    path = tmp_path / "continuation" / "receipt.json"
    path.parent.mkdir()
    path.write_text(first.model_dump_json(), encoding="utf8")
    assert read_trial_receipt(tmp_path, "platform")[1].elapsed_ms == 2
    first.rag_learning = True
    path.write_text(first.model_dump_json(), encoding="utf8")
    with pytest.raises(ValueError, match="继续回执"):
        read_trial_receipt(tmp_path, "platform")


@pytest.mark.parametrize("learning", [False, True])
def test_rag_attempt_isolated(cli: Mock, tmp_path: Path, learning: bool) -> None:
    task = TASKS[0]
    dest = tmp_path / "swe-offline" / "JP-001-platform"
    dest.parent.mkdir()
    dev._set_replies(
        cli,
        dev._decision("execution", Role.BACKEND_DEVELOPER),
        json.dumps(dev._DOCUMENT),
        dev._development_plan(dev._BACKEND_TASK),
        dev._completed("完成 [RAG-K11-used]" if learning else "完成 [RAG-K01-used]"),
        dev._PASSED,
        dev._AUDIT,
    )
    base = "a" * 40
    with (
        patch.object(swe_trial, "base_commit", return_value=base),
        patch.object(swe_trial, "freeze_methods", return_value=["K11"]) as freeze,
        patch.object(
            swe_trial,
            "prepare",
            side_effect=lambda root, *_: (root / "AGENTS.md").write_text(
                "测试规则", encoding="utf8"
            ),
        ),
        patch.object(swe_trial, "extract_patch", return_value=b"fixture"),
        patch("workbench.evaluation.trial_metrics.development_build_id", return_value="a" * 16),
        patch("workbench.models.codex_process.run_metered", side_effect=cli) as driver,
        patch("workbench.knowledge.search.timed_read") as daily,
    ):
        outcome = swe_trial.attempt(
            task,
            base,
            "gpt-test",
            "platform",
            dest,
            runtime_policy=True,
            rag=True,
            rag_learning=learning,
        )
    prompts = [call.kwargs["prompt"].decode() for call in driver.call_args_list]
    assert ["评测工程经验" in p for p in prompts] == [False, False, False, True, False, False]
    assert all("[RAG-" not in p for p in prompts[4:])
    assert outcome.request_id and (dest / "candidate.patch").exists()
    metrics = TrialMetrics.load(dest.parent, task.id, outcome.request_id)
    assert metrics and metrics.conditions.rag == trial.knowledge_version(
        ["K11"] if learning else None
    )
    assert outcome.rag_learning == learning and freeze.call_count == int(learning)
    usage = metrics.rag_assist(base, task.reference)
    assert usage and usage.status == "recorded"
    (entry,) = usage.entries
    assert entry.adoption == "used" and entry.tokens
    assert entry.lesson == ("K11" if learning else "K01")
    if learning:
        assert "先核对首个失败步骤" in prompts[3]
        assert "数据兼容与校验" not in prompts[3]
    else:
        assert entry.title == "数据兼容与校验"
    assert task.requirement not in metrics.model_dump_json()
    assert metrics.rag_assist("b" * 40, task.reference) != usage
    assert not trial.trial_reference("backend_developer", "task")
    daily.assert_not_called()


def test_rag_baseline_requires_matching_version(
    tmp_path: Path, benefit_pair: tuple[SweReport, SweReport]
) -> None:
    root = tmp_path / "output/tests"
    base, current = benefit_pair
    path = root / current.id / "JP-001-platform/metrics.json"
    record = TrialMetrics.model_validate_json(path.read_bytes())
    record.conditions.rag = trial.VERSION
    path.write_text(record.model_dump_json(), encoding="utf8")
    attach_assistance([base, current], root)
    result = current.cases[0].platform
    assert result and result.rag_assist and result.rag_assist.status == "unavailable"
    assert result.gemma_assist and result.gemma_assist.comparison == "no_baseline"


@pytest.mark.parametrize(
    "args",
    [
        ["--arm", "direct", "--runtime-policy", "--execute"],
        ["--arm", "platform", "--execute"],
        ["--arm", "platform", "--runtime-policy"],
        ["--arm", "platform", "--runtime-policy", "--execute", "--resume-access", "a" * 32, "1"],
    ],
)
def test_rag_cli_requires_new_runtime(args: list[str]) -> None:
    with (
        patch("sys.argv", ["swe", "run", "swe-x", "--case", "JP-002", "--rag", *args]),
        pytest.raises(SystemExit) as exc,
    ):
        swe_eval.main()
    assert exc.value.code == 2


def test_rag_usage_requires_exact_delivery_and_marker() -> None:
    role = "frontend_developer"
    with (
        evaluation_workspace("gpt-test", runtime_policy=True),
        trial.measure_rag("历史版本") as data,
    ):
        for index, (delivered, marker) in enumerate(
            [
                (False, "[RAG-K01-used]"),
                (True, "[RAG-K02-used]"),
                (True, "[RAG-K01-used] [RAG-K01-unused]"),
                (True, "[RAG-K01-unused]"),
            ]
        ):
            with trial.track_development("r", str(index) * 32, role, "repair"):
                body = trial.trial_reference(role, "repair")
                assert body and not trial.trial_reference(role, "task")
                trial.confirm_delivery("r", role, "repair", body if delivered else body[:-1])
                trial.record_adoption("完成 " + marker)
        assert [e.adoption for e in data.entries] == [None, None, None, "unused"]
        assert trial.describe(data.entries[0]).tokens is None
        with trial.track_development("r", "b" * 32, "test_engineer", "test"):
            assert not trial.trial_reference(role, "repair")
        with (
            patch.object(trial, "_retrieve", side_effect=ValueError("private")),
            trial.track_development("r", "c" * 32, role, "task"),
        ):
            assert not trial.trial_reference(role, "task")
        assert len(data.entries) == 5 and data.entries[-1].outcome == "error"
        assert "private" not in data.entries[-1].model_dump_json()
    assert trial._retrieve("无关联提问") is None


def test_rag_archive_and_api(tmp_path: Path) -> None:
    root = tmp_path / "output/tests"
    report = _benefit_round(
        root, "swe-current", exclusive=True, total=500, tools=[("file_read", 100)]
    )
    (tmp_path / REPORT_NAME).write_text(report.model_dump_json(), encoding="utf8")
    case = report.cases[0]
    assert case.platform and case.platform.request_id
    rid = case.platform.request_id
    dest = root / report.id / "JP-001-platform/metrics.json"
    metrics = TrialMetrics.model_validate_json(dest.read_bytes())
    assert metrics.rag_assist(case.base, case.reference) is None
    metrics.conditions.rag = "off"
    dest.write_text(metrics.model_dump_json(), encoding="utf8")
    attach_assistance([report], root)
    assert case.platform.rag_assist and case.platform.rag_assist.status == "off"
    with pytest.raises(ValueError):
        Outcome.model_validate(case.platform.model_dump(exclude={"gemma_assist"}))
    metrics.conditions.rag = trial.VERSION
    data = trial.Trial("测试", rid)
    metrics.record_rag(data, rid, case.base, case.reference)
    empty = metrics.rag_assist(case.base, case.reference)
    assert empty and empty.status == "recorded" and not empty.entries
    entry = trial.Observation(
        call_id="f" * 32,
        role="backend_developer",
        phase="task",
        outcome="hit",
        elapsed_ms=1.5,
        lesson="K01",
        delivered=True,
        adoption="used",
    )
    data.entries.append(entry)
    metrics.record_rag(data, rid, case.base, case.reference)
    metrics.runs.append(
        RoleMetrics(
            agent_call_id=entry.call_id,
            role=entry.role,
            phase=entry.phase,
            model=None,
            effort=None,
            read_quality=None,
            read_recovery=None,
            read_followup=None,
            tool_timings=None,
        )
    )
    dest.write_text(metrics.model_dump_json(), encoding="utf8")
    with TestClient(create_app(tmp_path), base_url=_ORIGIN) as client:
        result = client.get(SWE_PATH, headers=_HEADERS).json()["report"]
        assert client.get(SWE_HISTORY_PATH, headers=_HEADERS).json()["reports"] == [result]
        assist = result["cases"][0]["platform"]["rag_assist"]
        assert assist["status"] == "recorded" and assist["entries"][0]["tokens"] > 0
        assert "call_id" not in str(assist)
        for field, bad in (("lesson", "private"), ("adoption", "unused"), ("call_id", "0" * 32)):
            raw = json.loads(metrics.model_dump_json())
            raw["rag_usage"]["entries"][0][field] = bad
            dest.write_text(json.dumps(raw), encoding="utf8")
            side = client.get(SWE_PATH, headers=_HEADERS).json()["report"]["cases"][0]["platform"]
            assert side["rag_assist"]["status"] == "unavailable" and side["gemma_assist"]["usage"]
