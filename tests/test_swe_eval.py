"""只模拟开发入口和评测结果，不调用真实模型或宿主项目。"""

import json
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from backend.config import DevelopmentSettings
from workbench.agents import Role
from workbench.evaluation import swe_eval, swe_trial
from workbench.evaluation.swe_dataset import TASKS, extract_patch
from workbench.evaluation.trial_metrics import TrialMetrics
from workbench.logger.swe_usage import measure_trial, start_meter
from workbench.models import swe_driver
from workbench.models.codex_workspace import (
    codex_command,
    evaluation_workspace,
    in_evaluation,
)
from workbench.monitor.backend.swe_api import read_swe, read_swe_history
from workbench.tools import agent_tools
from workbench.tools.read_metrics import measure_read_requests

_TASK = TASKS[0]
_BASE = "1" * 40
_MODEL = "gpt-test"
_RID = "1" * 32


def test_workspace_layout_requires_new_calibration(tmp_path: Path) -> None:
    # 原题和隐藏测试不变。作答目录及文档版本变化后，不能沿用旧轮次。
    legacy = tuple(replace(task, workbench_layout=False) for task in TASKS)
    with patch.object(swe_eval, "TASKS", legacy):
        assert swe_eval._digest(_MODEL) == (
            "5c90ac190ba61fbc8ee01c7e3d55f0c3ca4d49d6981be744a484976de5a095d0"
        )
    with patch.object(swe_eval, "TASKS", (_TASK, *legacy[1:])):
        assert swe_eval._digest(_MODEL) == (
            "8c16ce77b15c884c70218779b69e2a9bd09042da3e5f8a63d043d265dd4fcfdf"
        )
    assert swe_eval._digest(_MODEL) == (
        "7fd03234cfb0dcab6f44eb65904dd37c59a3ea5bfb4f2946ab5996562279266f"
    )
    historical = b"core/monitor/backend/quiz_models.py\0core/monitor/backend/README.md"
    with patch("workbench.evaluation.swe_dataset.command", side_effect=[b"", historical, b"diff"]):
        assert extract_patch(tmp_path, legacy[0]) == b"diff"
    with (
        patch("workbench.evaluation.swe_dataset.command", side_effect=[b"", historical]),
        pytest.raises(ValueError, match="补丁超出范围"),
    ):
        extract_patch(tmp_path, _TASK)
    with (
        patch(
            "workbench.evaluation.swe_dataset.command",
            side_effect=[b"", b"workbench/evaluation/quiz_models.py"],
        ),
        pytest.raises(ValueError, match="补丁超出范围"),
    ):
        extract_patch(tmp_path, _TASK)


def test_sandbox_scoped_to_independent_copy() -> None:
    with pytest.raises(ValueError):
        codex_command("codex", True, native_agents=True)
    normal = codex_command("codex", True)
    with evaluation_workspace(_MODEL) as root:
        for writable, profile in [(False, "read-only"), (True, "workspace-write")]:
            path, command = codex_command("codex", writable)
            assert path == root and path != normal[0] and root.is_dir()
            assert profile in command and _MODEL in command
        with pytest.raises(RuntimeError), evaluation_workspace(_MODEL):
            pytest.fail("不应启动递归评测")
    assert not root.exists() and not in_evaluation()
    assert codex_command("codex", True) == normal


@pytest.mark.parametrize(
    "extra",
    [
        ["--arm", "platform", "--case", "JP-001", "--execute"],
        ["--arm", "direct", "--case", "JP-002", "--execute"],
        ["--arm", "direct", "--case", "JP-001"],
        ["--arm", "direct", "--case", "JP-001", "--execute", "--fork"],
        ["--arm", "direct", "--case", "JP-001", "--execute", "--resume-access", _RID, "1"],
    ],
)
def test_native_cli_rejects_out_of_scope(extra: list[str]) -> None:
    with (
        patch("sys.argv", ["swe_eval", "run", "swe-test", "--native-agents", *extra]),
        pytest.raises(SystemExit) as error,
    ):
        swe_eval.main()
    assert error.value.code == 2


def test_native_direct_round_trip(prepared: Path) -> None:
    now = 0

    def exchange(child: object, session: swe_driver._Session, *args: object) -> None:
        nonlocal now
        assert "agents.max_threads=3" in session.args and "agents.max_depth=1" in session.args
        assert "sandbox_workspace_write.network_access=false" in session.args
        assert "features.multi_agent_v2=true" in session.args
        prompt = session.turn["input"][0]["text"]
        assert "spawn_agent" in prompt and "调用其他代理" not in prompt
        assert _TASK.requirement in prompt and "禁止子 Agent 修改文件" in prompt

        def send(**data: Any) -> None:
            session.receive(json.dumps(data).encode())

        def event(key: str, method: str, **data: Any) -> None:
            send(method=method, params=dict(threadId=key, turnId=key, **data))

        send(id=1, result={})
        send(
            id=2,
            result=dict(
                activePermissionProfile=dict(id=":workspace"),
                approvalPolicy="never",
                thread=dict(id="root", ephemeral=True),
                model=_MODEL,
                reasoningEffort="low",
                cwd=str(session.cwd),
                runtimeWorkspaceRoots=[str(session.cwd)],
                sandbox=dict(type="workspaceWrite", networkAccess=False),
            ),
        )
        send(id=3, result=dict(turn=dict(id="root")))
        for key in ("root", "test", "review"):
            event(key, "turn/started", turn=dict(id=key, rootTurnId="root"))
        for key in ("test", "root", "review"):
            item = dict(
                id="same",
                type="commandExecution",
                command="git diff secret-path",
                exitCode=0,
                aggregatedOutput="private-output",
                durationMs=10,
            )
            event(key, "item/completed", item=item)
            event(key, "item/completed", item=item)
            now += 1_000_000
            counts = dict(inputTokens=100, cachedInputTokens=90, outputTokens=5)
            event(key, "thread/tokenUsage/updated", tokenUsage=dict(total=counts, last=counts))
            event(key, "thread/tokenUsage/updated", tokenUsage=dict(total=counts, last=counts))
        for key in ("review", "test", "root"):
            event(key, "turn/completed", turn=dict(id=key, status="completed"))
            assert session.events.has_completed == (key == "root")

    argv = [
        "swe_eval",
        "run",
        prepared.name,
        "--case",
        "JP-001",
        "--arm",
        "direct",
        "--execute",
        "--native-agents",
    ]
    with (
        patch("sys.argv", argv),
        patch.object(swe_eval, "_OUTPUT", prepared.parent),
        patch.object(
            swe_trial,
            "get_development_settings",
            return_value=DevelopmentSettings(enabled=True, allow_writes=True, auto_route=False),
        ),
        patch.object(swe_trial, "resolve_codex_cli", return_value="codex"),
        patch.object(swe_trial, "perf_counter", side_effect=[0.0, 1.0, 1.003]),
        patch("workbench.logger.swe_usage.perf_counter_ns", side_effect=lambda: now),
        patch.object(swe_driver, "_open_child") as opened,
        patch.object(swe_driver, "_exchange", side_effect=exchange),
        patch.object(swe_driver, "_finish"),
        patch.object(swe_trial, "extract_patch", return_value=b"patch"),
    ):
        swe_eval.main()
        opened.assert_called_once()
    with patch.object(swe_eval, "checks", return_value={"fix": True, "keep": True}):
        report = swe_eval.publish(prepared, prepared / "logs")
    assert read_swe_history(prepared / "logs").reports == [report]
    d = report.cases[0].direct
    assert d and d.status == "resolved" and "原生多 Agent" in d.reason
    assert (d.input_tokens, d.output_tokens, d.elapsed_ms) == (300, 15, 3)
    assert d.stages and sum(s.elapsed_ms for s in d.stages) == 3
    assert d.tool_counts and d.tool_counts.total == 3
    assert d.tool_trace and len(d.tool_trace) == 3
    assert d.cache_calls and all(c.prompt_chars is None for c in d.cache_calls)
    assert sum(c.cached_input_tokens for c in d.cache_calls) == 270
    raw = report.model_dump_json()
    assert "secret-path" not in raw and "private-output" not in raw


def test_new_test_allowed_existing_test_rejected(tmp_path: Path) -> None:
    with (
        patch(
            "workbench.evaluation.swe_dataset.command",
            side_effect=[b"", b"tests/test_case.py", b"exists"],
        ),
        pytest.raises(ValueError),
    ):
        extract_patch(tmp_path, _TASK)
    with patch(
        "workbench.evaluation.swe_dataset.command",
        side_effect=[b"", b"tests/test_case.py", b"", b"diff"],
    ):
        assert extract_patch(tmp_path, _TASK) == b"diff"


@pytest.fixture
def prepared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(swe_eval, "TASKS", (_TASK,))
    monkeypatch.setattr(swe_eval, "base_commit", lambda t: _BASE)
    monkeypatch.setattr(swe_trial, "base_commit", lambda t: _BASE)
    monkeypatch.setattr(swe_trial, "prepare", lambda root, base, task: None)
    with patch.object(
        swe_eval, "checks", side_effect=[{"fix": False, "keep": True}, {"fix": True, "keep": True}]
    ):
        folder = tmp_path / "swe-test"
        folder.mkdir()
        swe_eval.calibrate(folder, _MODEL)
    return folder


@pytest.mark.parametrize("enabled", [True, False])
def test_read_requests_archive_is_bound_and_rejects_free_text(
    prepared: Path, enabled: bool
) -> None:
    with patch(
        "workbench.evaluation.trial_metrics.get_development_settings",
        return_value=DevelopmentSettings(standard_tools=enabled),
    ):
        archived = TrialMetrics.start(prepared, _TASK.id, "standard", False)
    archived.request_id = _RID
    dest = prepared / "JP-001-platform"
    dest.mkdir()
    if enabled:
        with measure_read_requests() as sample:
            sample.record(
                prepared,
                Role.TEST_ENGINEER,
                [("read_batch", {"items": ["tests/test_example.py"]})],
                [agent_tools._result("restricted", "access_denied", name="read_batch")],
            )
            archived.read_requests = sample.snapshot()
    (dest / "metrics.json").write_text(archived.model_dump_json(), encoding="utf8")
    record = TrialMetrics.load(prepared, _TASK.id, _RID)
    assert record
    if not enabled:
        assert record.read_requests is None and "read_requests" not in record.model_dump()
        return
    assert record.read_requests and record.read_requests[Role.TEST_ENGINEER].errors == {
        "access_denied": 1
    }
    raw = record.model_dump_json()
    assert "example" not in raw and "restricted" not in raw
    for before, after in (
        ("test_engineer", "arbitrary"),
        ("access_denied", "arbitrary"),
        ('"read_batch":1', '"read_batch":true'),
        ('"test":1', '"test":2'),
        ('"truncated":0', '"truncated":1'),
        ('"standard"', '"resume"'),
    ):
        assert before in raw
        with pytest.raises(ValueError):
            TrialMetrics.model_validate_json(raw.replace(before, after))


@pytest.mark.parametrize(
    ("fix", "keep", "expected"),
    [(True, True, "resolved"), (True, False, "unresolved"), (False, True, "unresolved")],
)
def test_grade_requires_both_groups(prepared: Path, fix: bool, keep: bool, expected: str) -> None:
    dest = prepared / "JP-001-direct"
    with (
        patch.object(swe_trial, "_direct", return_value=(24, 3)),
        patch.object(swe_trial, "extract_patch", return_value=b"patch"),
    ):
        swe_trial.attempt(_TASK, _BASE, _MODEL, "direct", dest)
        with pytest.raises(FileExistsError):
            swe_trial.attempt(_TASK, _BASE, _MODEL, "direct", dest)
    with patch.object(swe_eval, "checks", return_value={"fix": fix, "keep": keep}):
        report = swe_eval.publish(prepared, prepared / "logs")
    assert read_swe(prepared / "logs").report == report
    assert read_swe_history(prepared / "logs").reports == [report]
    row = report.cases[0]
    assert row.platform is None and row.direct and row.direct.status == expected
    assert row.direct.fixed == int(fix) and row.direct.retained == int(keep)
    (dest / "candidate.patch").write_bytes(b"changed")
    with patch.object(swe_eval, "checks") as check:
        result = swe_eval.publish(prepared, prepared / "logs").cases[0].direct
        assert result and result.status == "error"
        check.assert_not_called()
    (prepared / "logs" / "swe-latest.json").unlink()
    assert read_swe_history(prepared / "logs").reports[0].cases[0].direct == result


def test_both_arms_publish_the_same_tool_metrics(prepared: Path) -> None:
    def collect(role: str) -> tuple[int, int]:
        meter = start_meter(role)
        for index in range(400):
            item = dict(
                id=str(index),
                type="commandExecution",
                command="git diff private-path",
                durationMs=5,
                aggregatedOutput="private-output",
                exitCode=0,
            )
            meter.observe("item/completed", {"item": item})
            n = index + 1
            total = dict(inputTokens=10 * n, cachedInputTokens=3 * n, outputTokens=n)
            meter.observe("thread/tokenUsage/updated", {"tokenUsage": {"total": total}})
        return 4000, 400

    old_dest = prepared / "JP-001-platform"
    old_dest.mkdir()
    old_receipt = swe_trial.TrialReceipt(
        status="blocked",
        reason="历史工作台回执",
        elapsed_ms=5000,
        input_tokens=4000,
        output_tokens=400,
        fixed=None,
        retained=None,
        request_id=_RID,
    )
    with measure_trial() as meters:
        collect("backend_developer")
        swe_trial._record_stages(old_receipt, meters, old_dest)
    (old_dest / "receipt.json").write_text(old_receipt.model_dump_json(), encoding="utf8")
    with (
        patch.object(swe_trial, "_direct", side_effect=lambda *_: collect("direct")),
        patch.object(swe_trial, "extract_patch", return_value=b"patch"),
        patch.object(swe_eval, "checks", return_value={"fix": True, "keep": True}),
    ):
        dest = prepared / "JP-001-direct"
        swe_trial.attempt(_TASK, _BASE, _MODEL, "direct", dest)
        assert (dest / "receipt.json").stat().st_size > 65536
        assert (old_dest / "receipt.json").stat().st_size > 65536
        report = swe_eval.publish(prepared, prepared / "logs")
        row = report.cases[0]
        assert row.direct and row.direct.tool_trace and row.platform and row.platform.tool_trace
        left, right = row.direct.tool_trace[0], row.platform.tool_trace[0]
        assert left.role == "direct" and right.role == "backend_developer"
        assert [r.tools for r in left.responses] == [r.tools for r in right.responses]
        assert "private-" not in report.model_dump_json()
        assert read_swe_history(prepared / "logs").reports == [report]
        assert left.responses[0].tools[0].subtypes == ["git_read"]
        # 仅二级标签超过限额时，双方仍可按混合、位置和角色分析。
        with patch.object(swe_eval, "_REPORT_BYTES", len(report.model_dump_json().encode()) - 256):
            compact = swe_eval.publish(prepared, prepared / "logs").cases[0]
        for arm_result in (compact.direct, compact.platform):
            assert arm_result and arm_result.tool_trace
            assert arm_result.tool_trace[0].responses[0].tools[0].subtypes is None
            assert len(arm_result.tool_trace[0].responses) == 400
        with patch.object(swe_eval, "_REPORT_BYTES", 65536):
            small = swe_eval.publish(prepared, prepared / "logs").cases[0]
        assert small.direct and not small.direct.tool_trace and small.direct.tool_counts
        assert small.platform and not small.platform.tool_trace and small.platform.tool_counts


def test_import_only_trusted_legacy_report(prepared: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    logs = prepared / "logs"
    report = prepared / "report.json"
    raw = json.loads((prepared / "dataset.json").read_bytes())
    report.write_text(json.dumps(raw), encoding="utf8")
    monkeypatch.setattr(swe_eval, "_OUTPUT", prepared.parent)
    monkeypatch.setattr(swe_eval, "get_llm_log_directory", lambda settings: logs)
    monkeypatch.setattr(swe_eval, "get_development_settings", DevelopmentSettings)
    with (
        patch.object(swe_eval, "checks") as check,
        patch.object(swe_eval, "attempt") as attempt,
        patch("sys.argv", ["swe_eval", "archive", prepared.name]),
    ):
        swe_eval.main()
        swe_eval.archive(prepared, logs)
        check.assert_not_called()
        attempt.assert_not_called()
    assert read_swe(logs).report is None
    assert read_swe_history(logs).reports[0].model_dump() == raw
    for changes in ({"id": "swe-wrong"}, {"model": "conflict"}, {"command": "private"}):
        report.write_text(json.dumps(raw | changes), encoding="utf8")
        with pytest.raises(ValueError):
            swe_eval.archive(prepared, logs)
    assert read_swe_history(logs).reports[0].model_dump() == raw


@pytest.mark.parametrize("args", [["../swe-other"], ["swe-test", "--execute"]])
def test_archive_rejects_invalid_arguments(args: list[str]) -> None:
    with (
        patch.object(swe_eval, "archive") as archive,
        patch("sys.argv", ["swe_eval", "archive", *args]),
        pytest.raises(SystemExit),
    ):
        swe_eval.main()
    archive.assert_not_called()


@pytest.mark.parametrize(
    "legacy_flags",
    [
        ["--arm", "platform"],
        ["--arm", "platform", "--resume-access", _RID, "1"],
        ["--arm", "direct", "--runtime-policy"],
        ["--arm", "direct", "--fork"],
    ],
)
def test_legacy_swe_cli_rejects_before_reading_or_launching(
    tmp_path: Path, legacy_flags: list[str]
) -> None:
    with (
        patch(
            "sys.argv",
            ["swe_eval", "run", "swe-test", "--case", _TASK.id, "--execute", *legacy_flags],
        ),
        patch.object(swe_eval, "_OUTPUT", tmp_path),
        patch.object(swe_eval, "_read") as read,
        patch.object(swe_eval, "attempt") as attempt,
        pytest.raises(SystemExit) as error,
    ):
        swe_eval.main()
    assert error.value.code == 2
    read.assert_not_called()
    attempt.assert_not_called()
    assert not list(tmp_path.iterdir())


def test_legacy_swe_callable_rejects_before_creating_run(tmp_path: Path) -> None:
    with (
        patch.object(swe_trial, "base_commit") as base,
        patch.object(swe_trial, "evaluation_workspace") as workspace,
        pytest.raises(ValueError, match="SWE 运行和续跑已退役"),
    ):
        swe_trial.attempt(
            _TASK, _BASE, _MODEL, "platform", tmp_path / "platform", resume_access=(_RID, 1)
        )
    base.assert_not_called()
    workspace.assert_not_called()
    assert not list(tmp_path.iterdir())


def test_failed_run_and_tampered_dataset(prepared: Path) -> None:
    with (
        patch.object(swe_trial, "_direct", side_effect=RuntimeError("sensitive")),
        pytest.raises(RuntimeError),
    ):
        swe_trial.attempt(_TASK, _BASE, _MODEL, "direct", prepared / "JP-001-direct")
    report = swe_eval.publish(prepared, prepared / "logs")
    score = report.cases[0].direct
    assert score and score.status == "error" and "sensitive" not in score.reason
    path = prepared / "dataset.json"
    raw = json.loads(path.read_text(encoding="utf8"))
    raw["cases"][0]["base"] = "2" * 40
    path.write_text(json.dumps(raw), encoding="utf8")
    with pytest.raises(ValueError):
        swe_eval.publish(prepared, prepared / "logs")
    assert read_swe(prepared / "logs").report == report
