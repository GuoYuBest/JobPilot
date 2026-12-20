"""只模拟开发入口和评测结果，不调用真实模型或宿主项目。"""

import json
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import workbench.workflow.entry as development
from backend.config import DevelopmentSettings
from workbench.agents import Role
from workbench.context.source_context import build_source_context
from workbench.evaluation import swe_eval, swe_trial
from workbench.evaluation.swe_dataset import TASKS, extract_patch
from workbench.evaluation.trial_metrics import TrialMetrics
from workbench.logger.swe_usage import start_meter
from workbench.models import swe_driver
from workbench.models.codex_workspace import (
    codex_command,
    evaluation_root,
    evaluation_workspace,
    in_evaluation,
)
from workbench.monitor.backend.swe_api import read_swe, read_swe_history
from workbench.retrieval.project_ranking import retrieval_session
from workbench.tools import agent_tools, retrieval_scope, search_delivery
from workbench.tools.evidence_scope import current_evidence
from workbench.tools.read_metrics import current_read_requests
from workbench.tools.tool_reply import decode_reply
from workbench.workflow.entry import ChatRequest, DevelopmentTask
from workbench.workflow.intent import RouteResult
from workbench.workflow.task_decisions import get_decision_actions
from workbench.workflow.task_store import TaskSession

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


def test_manual_evaluation_rechecks_original_plan() -> None:
    current = DevelopmentTask(
        request_id=_RID, request=ChatRequest(text=_TASK.prompt), revision=4, is_evaluation=True
    )
    settings = DevelopmentSettings(enabled=True, auto_route=False, allow_writes=True)
    with (
        patch.object(development, "_get_service") as service,
        patch.object(development, "is_request_tracked", return_value=True),
        patch.object(development, "open_task_store"),
        patch.object(development, "log_event"),
    ):

        def invoke() -> RouteResult:
            return development._dispatch_request(
                _TASK.prompt,
                _RID,
                execute=True,
                session=TaskSession(current),
                settings=settings,
                store=None,
            )

        assert invoke().status == "unavailable"
        service.assert_not_called()
        with evaluation_workspace(_MODEL) as root:
            invoke()
        options = service.return_value.router.route.call_args.kwargs
        assert options["context"].root == root
        assert options["plan_execution"] and options["recorder"].task == current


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
    def respond(text: str, *, execute: bool) -> RouteResult:
        root = evaluation_root()
        reads = current_read_requests()
        assert root and execute and text == _TASK.prompt
        if enabled:
            assert reads
            reads.record(
                root,
                Role.TEST_ENGINEER,
                [("read_batch", {"items": ["tests/test_example.py"]})],
                [agent_tools._result("restricted", "access_denied", name="read_batch")],
            )
        else:
            assert reads is None
        return RouteResult(status="clarify", message="等待", request_id=_RID)

    with (
        patch(
            "workbench.evaluation.trial_metrics.get_development_settings",
            return_value=DevelopmentSettings(standard_tools=enabled),
        ),
        patch.object(swe_trial, "run_development", side_effect=respond),
        patch.object(swe_trial, "_tokens", return_value=(None, None)),
        patch.object(swe_trial, "get_development_task", return_value=None),
    ):
        swe_trial.attempt(_TASK, _BASE, _MODEL, "platform", prepared / "JP-001-platform")
    assert current_read_requests() is None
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


def test_runtime_search_checks_the_request_but_ranks_the_whole_prompt(prepared: Path) -> None:
    target = _TASK.production_paths[0]
    other = "workbench/tools/other.py"
    original = agent_tools._result(
        f"{target}:1: class Run:\n{other}:2: Run()" + "x" * 2600, name="search_code"
    )

    def respond(text: str, *, execute: bool) -> RouteResult:
        root = evaluation_root()
        assert root and text == _TASK.prompt and execute
        assert retrieval_scope.resolve_discovery_query(root.parent, text) is None
        assert retrieval_scope.resolve_discovery_query(root, "定位 Run 类") is None
        assert retrieval_scope.resolve_discovery_query(root, text) == (text, [target])
        replies = [original]
        with retrieval_session(text, "gemma_code"):
            search_delivery.filter_search_results(
                root,
                Role.BACKEND_DEVELOPER,
                [("search_code", {"query": "Run"})],
                replies,
                lambda: None,
            )
            assert decode_reply("search_code", replies[0]).truncated
            assert select.call_args.args[0] == text
        return RouteResult(status="error", message="模拟结束")

    with (
        patch.object(swe_trial, "run_development", side_effect=respond) as run,
        patch.object(retrieval_scope, "_catalog", return_value=[target, other]),
        patch.object(search_delivery, "select_candidates", return_value=(1,)) as select,
    ):
        swe_trial.attempt(
            _TASK, _BASE, _MODEL, "platform", prepared / "JP-001-platform", runtime_policy=True
        )
        run.assert_called_once()
        select.assert_called_once()
    assert retrieval_scope.resolve_discovery_query(prepared, "定位 Run 类") == ("定位 Run 类", [])
    assert retrieval_scope.resolve_discovery_query(prepared, _TASK.prompt) is None


def test_platform_search_uses_public_fields_only_in_the_current_copy(prepared: Path) -> None:
    sources = {
        _TASK.production_paths[0]: "class Run:\n    version = 1\n",
        "workbench/monitor/backend/store.py": (
            "from .quiz_models import Run\ndef save(): return Run()"
        ),
        "tests/test_model.py": (
            "from workbench.monitor.backend.quiz_models import Run\ndef test_run(): Run()"
        ),
    }

    def respond(text: str, *, execute: bool) -> RouteResult:
        root = evaluation_root()
        assert root and text == _TASK.prompt and execute
        with retrieval_session(text, "gemma_code"):
            assert not build_source_context(root.parent, "task", role=Role.BACKEND_DEVELOPER)
            context = build_source_context(root, "task", role=Role.BACKEND_DEVELOPER)
            assert "class Run:" in context and "def save(): return Run()" in context
            assert "def test_run(): Run()" in context
            assert _TASK.suite not in context and _TASK.reference not in context
        return RouteResult(status="error", message="模拟结束")

    with (
        patch.object(swe_trial, "run_development", side_effect=respond) as run,
        patch.object(retrieval_scope, "_catalog", return_value=list(sources)),
        patch.object(retrieval_scope, "load_sources", return_value=sources) as load,
        patch.object(retrieval_scope, "log_event"),
        patch("workbench.models.gemma.GemmaSession.keywords", side_effect=AssertionError),
    ):
        swe_trial.attempt(_TASK, _BASE, _MODEL, "platform", prepared / "JP-001-platform")
        run.assert_called_once()
        assert load.call_count == 2
        with retrieval_session(_TASK.prompt, "static"):
            assert not build_source_context(prepared, "task", role=Role.BACKEND_DEVELOPER)
            assert load.call_count == 2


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

    def respond(text: str, *, execute: bool) -> RouteResult:
        collect("backend_developer")
        return RouteResult(status="clarify", message="等待", request_id=_RID)

    with (
        patch.object(swe_trial, "_direct", side_effect=lambda *_: collect("direct")),
        patch.object(swe_trial, "extract_patch", return_value=b"patch"),
        patch.object(swe_trial, "run_development", side_effect=respond),
        patch.object(swe_trial, "_tokens", return_value=(4000, 400)),
        patch.object(swe_trial, "get_development_task", return_value=None),
        patch.object(swe_eval, "checks", return_value={"fix": True, "keep": True}),
    ):
        for arm in ("direct", "platform"):
            dest = prepared / ("JP-001-" + arm)
            swe_trial.attempt(_TASK, _BASE, _MODEL, arm, dest)
            assert (dest / "receipt.json").stat().st_size > 65536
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
    "mode", ["--fork", "--warm-fork", "--warm-fork --code-map", "--runtime-policy"]
)
@pytest.mark.parametrize(
    "args",
    [
        ["prepare"],
        ["grade", "--execute"],
        ["archive"],
        ["run", "--case", _TASK.id, "--arm", "direct", "--execute"],
        ["run", "--case", _TASK.id, "--arm", "platform"],
        ["run", "--case", _TASK.id, "--arm", "platform", "--execute", "--resume-access", _RID, "1"],
        ["run", "--arm", "platform", "--execute", "--fork", "--warm-fork"],
    ],
)
def test_modes_only_for_new_workbench_trial(args: list[str], mode: str) -> None:
    with (
        patch("sys.argv", ["swe_eval", args[0], "swe-test", *args[1:], *mode.split()]),
        pytest.raises(SystemExit) as caught,
    ):
        swe_eval.main()
    assert caught.value.code == 2


@pytest.mark.parametrize("other", ["--fork", "--warm-fork", "--code-map"])
def test_runtime_policy_requires_independent_trial(prepared: Path, other: str) -> None:
    args = ["swe_eval", "run", prepared.name, "--case", _TASK.id, "--arm", "platform", "--execute"]
    with (
        patch("sys.argv", [*args, "--runtime-policy", other]),
        patch.object(swe_eval, "_OUTPUT", prepared.parent),
        patch.object(swe_eval, "attempt") as attempt,
        pytest.raises(SystemExit) as caught,
    ):
        swe_eval.main()
    assert caught.value.code == 2
    attempt.assert_not_called()


def test_force_gemma_requires_exclusive_and_all_stages(prepared: Path) -> None:
    args = ["swe_eval", "run", prepared.name, "--case", _TASK.id, "--arm", "platform", "--execute"]
    args.extend(["--runtime-policy", "--force-gemma"])
    dest = prepared / "JP-001-platform"
    with patch("sys.argv", args), pytest.raises(SystemExit) as error:
        swe_eval.main()
    assert error.value.code == 2
    with pytest.raises(ValueError, match="独占"):
        swe_trial.attempt(
            _TASK, _BASE, _MODEL, "platform", dest, runtime_policy=True, force_gemma=True
        )
    settings = DevelopmentSettings(standard_tools=True, project_retrieval="gemma_code")
    for stage in "abcdefghi":
        stages = settings.gemma_stages.model_copy(update={stage: False})
        disabled = settings.model_copy(update={"gemma_stages": stages})
        with (
            patch.object(swe_trial, "get_development_settings", return_value=disabled),
            pytest.raises(ValueError, match="须开启"),
        ):
            swe_trial.attempt(
                _TASK,
                _BASE,
                _MODEL,
                "platform",
                dest,
                runtime_policy=True,
                gemma_only=True,
                force_gemma=True,
            )
    assert not dest.exists()


@pytest.mark.parametrize("forced", [False, True])
def test_gemma_trigger_is_scoped_and_archived(prepared: Path, forced: bool) -> None:
    args = ["swe_eval", "run", prepared.name, "--case", _TASK.id, "--arm", "platform", "--execute"]
    args.extend(["--runtime-policy", "--gemma-only"])
    if forced:
        args.append("--force-gemma")
    settings = DevelopmentSettings(standard_tools=True, project_retrieval="gemma_code")

    def respond(text: str, *, execute: bool) -> RouteResult:
        scope = current_evidence()
        assert scope and scope.force_gemma is forced and execute and text == _TASK.prompt
        return RouteResult(status="clarify", message="等待", request_id=_RID)

    with (
        patch("sys.argv", args),
        patch.object(swe_eval, "_OUTPUT", prepared.parent),
        patch.object(swe_trial, "get_development_settings", return_value=settings),
        patch("workbench.evaluation.trial_metrics.get_development_settings", return_value=settings),
        patch.object(swe_trial, "run_development", side_effect=respond) as run,
        patch.object(swe_trial, "_tokens", return_value=(None, None)),
        patch.object(swe_trial, "get_development_task", return_value=None),
    ):
        swe_eval.main()
    run.assert_called_once()
    assert current_evidence() is None
    record = TrialMetrics.load(prepared, _TASK.id, _RID)
    assert record and record.conditions.force_gemma is forced
    assert ("force_gemma" in record.conditions.model_dump()) is forced
    if forced:
        raw = record.model_dump()
        raw["conditions"]["mode"] = "standard"
        with pytest.raises(ValueError, match="独占"):
            TrialMetrics.model_validate(raw)


@pytest.mark.parametrize("fork", [False, True])
def test_code_map_requires_warm_fork(prepared: Path, fork: bool) -> None:
    args = ["swe_eval", "run", prepared.name, "--case", _TASK.id, "--arm", "platform", "--execute"]
    if fork:
        args.append("--fork")
    dest = prepared / f"{_TASK.id}-platform"
    with (
        patch("sys.argv", [*args, "--code-map"]),
        patch.object(swe_eval, "_OUTPUT", prepared.parent),
        patch.object(swe_eval, "attempt") as attempt,
        pytest.raises(SystemExit) as caught,
    ):
        swe_eval.main()
    assert caught.value.code == 2
    attempt.assert_not_called()
    with pytest.raises(ValueError, match="预热分叉"):
        swe_trial.attempt(_TASK, _BASE, _MODEL, "platform", dest, fork=fork, code_map=True)
    assert not dest.exists()


@pytest.mark.parametrize(
    "mode", ["", "--fork", "--warm-fork", "--warm-fork --code-map", "--runtime-policy"]
)
def test_workbench_fork_modes_and_warmup_usage(prepared: Path, mode: str) -> None:
    roles = ["intent", "project_manager"]
    if "--warm-fork" in mode:
        roles.insert(1, "warmup")
    if "--code-map" in mode:
        roles.insert(1, "warmup")
    args = ["swe_eval", "run", prepared.name, "--case", _TASK.id, "--arm", "platform", "--execute"]
    args.extend(mode.split())

    def respond(text: str, *, execute: bool) -> RouteResult:
        for i, role in enumerate(roles):
            meter = start_meter(role, text)
            total = dict(inputTokens=24, cachedInputTokens=i * 6, outputTokens=3)
            meter.observe("thread/tokenUsage/updated", {"tokenUsage": {"total": total}})
        return RouteResult(status="clarify", message="等待", request_id=_RID)

    dest = prepared / f"{_TASK.id}-platform"
    with (
        patch("sys.argv", args),
        patch.object(swe_eval, "_OUTPUT", prepared.parent),
        patch.object(swe_eval, "attempt", wraps=swe_trial.attempt) as attempt,
        patch.object(swe_trial, "fork_session", autospec=True) as scope,
        patch.object(swe_trial, "run_development", side_effect=respond),
        patch.object(swe_trial, "_tokens", return_value=(24 * len(roles), 3 * len(roles))),
        patch.object(swe_trial, "get_development_task", return_value=None),
    ):
        swe_eval.main()
        if mode == "--runtime-policy":
            assert attempt.call_args.kwargs["runtime_policy"] is True
            scope.assert_not_called()
        elif "--code-map" in mode:
            assert attempt.call_args.kwargs["code_map"] is True
            scope.assert_called_once_with(warm=True, code_map=True)
        elif mode:
            assert "code_map" not in attempt.call_args.kwargs
            scope.assert_called_once_with(warm=mode == "--warm-fork")
        else:
            scope.assert_not_called()
    report = swe_eval.publish(prepared, prepared / "logs")
    assert report.model == (
        f"runtime[{_TASK.id}] / base={_MODEL}" if mode == "--runtime-policy" else _MODEL
    )
    assert swe_eval._read(prepared)[0].model == _MODEL
    side = report.cases[0].platform
    assert side and side.cache_calls and side.tool_trace and side.stages
    assert [row.role for row in side.cache_calls] == [row.role for row in side.tool_trace] == roles
    assert [row.first_cached_input_tokens for row in side.cache_calls] == [
        i * 6 for i in range(len(roles))
    ]
    assert side.input_tokens == 24 * len(roles)
    assert side.output_tokens == 3 * len(roles)
    assert side.stages[0].responses == len(roles)
    assert side.stages[0].cached_input_tokens == sum(i * 6 for i in range(len(roles)))
    assert json.loads((dest / "usage.json").read_bytes()) == [
        [row.responses[0].model_dump(exclude={"tools"})] for row in side.tool_trace
    ]
    assert read_swe_history(prepared / "logs").reports == [report]


def test_no_replay_on_pause(prepared: Path) -> None:
    current = DevelopmentTask(
        request_id=_RID, request=ChatRequest(text=_TASK.prompt), is_evaluation=True
    )
    assert "confirm" not in get_decision_actions(current)
    with (
        patch.object(
            swe_trial,
            "run_development",
            return_value=RouteResult(status="clarify", message="等待", request_id=_RID),
        ) as run,
        patch.object(swe_trial, "_tokens", return_value=(None, None)),
        patch.object(swe_trial, "get_development_task", return_value=current),
    ):
        outcome = swe_trial.attempt(_TASK, _BASE, _MODEL, "platform", prepared / "JP-001-platform")
        run.assert_called_once_with(_TASK.prompt, execute=True)
        assert outcome.status == "blocked"
        with evaluation_workspace(_MODEL) as root, pytest.raises(ValueError):
            swe_trial._resume_access(_TASK, root, _RID, 1)
    with patch.object(swe_eval, "checks") as check:
        score = swe_eval.publish(prepared, prepared / "logs").cases[0].platform
        assert score and score.status == "blocked" and score.request_id == _RID
        check.assert_not_called()


@pytest.mark.parametrize("unwritable", [False, True])
def test_context_counts_stay_in_trial_directory(
    prepared: Path, unwritable: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    dest = prepared / "JP-001-platform"
    parts = dict(
        root_chars=0,
        reference_chars=0,
        role_chars=0,
        instructions_chars=0,
        task_chars=len(_TASK.prompt),
        envelope_chars=0,
        schema_chars=50,
    )

    def respond(text: str, *, execute: bool) -> RouteResult:
        if unwritable:
            (dest / "context.json").mkdir()
            (dest / "activity.json").mkdir()
        meter = start_meter("intent", text, parts=parts)
        meter.observe("item/completed", {"item": dict(type="commandExecution", id="private-id")})
        total = dict(inputTokens=24, cachedInputTokens=8, outputTokens=3)
        meter.observe("thread/tokenUsage/updated", {"tokenUsage": {"total": total}})
        return RouteResult(status="clarify", message="等待", request_id=_RID)

    with (
        patch.object(swe_trial, "run_development", side_effect=respond),
        patch.object(swe_trial, "_tokens", return_value=(24, 3)),
        patch.object(swe_trial, "get_development_task", return_value=None),
    ):
        swe_trial.attempt(_TASK, _BASE, _MODEL, "platform", dest)
    if unwritable:
        errors = capsys.readouterr().err
        assert "首轮上下文明细未能完整写入" in errors
        assert "响应活动明细未能完整写入" in errors
    else:
        assert json.loads((dest / "context.json").read_text(encoding="utf8")) == [parts]
        activity = json.loads((dest / "activity.json").read_text(encoding="utf8"))
        assert activity[0][0]["completed_commands"] == 1
        assert activity[0][0]["pending_commands"] == 0
    with patch.object(swe_eval, "checks") as check:
        report = swe_eval.publish(prepared, prepared / "logs")
        check.assert_not_called()
    assert report.cases[0].platform and report.cases[0].platform.cache_calls
    assert "schema_chars" not in report.model_dump_json()
    assert "schema_chars" not in (dest / "receipt.json").read_text(encoding="utf8")
    assert not (prepared / "logs" / "context.json").exists()
    assert "pending_commands" not in report.model_dump_json()
    assert "pending_commands" not in (dest / "receipt.json").read_text(encoding="utf8")
    assert not (prepared / "logs" / "activity.json").exists()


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
