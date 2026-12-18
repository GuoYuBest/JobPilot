"""GP-001 单侧执行、作用域、计量和独立判分，全部使用临时目录和模拟渠道。"""

import json
from contextlib import nullcontext
from contextvars import copy_context
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from workbench.agents import Role
from workbench.evaluation import gp_eval, gp_scope
from workbench.evaluation.gp_case import GP_LIMIT_TASK, GP_TASK
from workbench.logger.swe_usage import TurnMeter
from workbench.workflow.entry import ChatRequest

_NAME = "gp-001-sample"
_RID = "a" * 32
_OTHER = "b" * 32


def _main(action: str, *args: str, name: str = _NAME) -> None:
    with patch("sys.argv", ["gp_eval", action, name, *args]):
        gp_eval.main()


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "copy"
    root.mkdir()
    monkeypatch.setattr(gp_eval, "_OUTPUT", tmp_path)
    monkeypatch.setattr(gp_eval, "_publish", Mock())
    monkeypatch.setattr(gp_scope, "evaluation_root", lambda: root)
    monkeypatch.setattr(gp_eval, "evaluation_workspace", lambda _: nullcontext(root))
    monkeypatch.setattr(gp_eval, "base_commit", lambda _: "frozen")
    monkeypatch.setattr(gp_eval, "calibrate_gp", lambda *, task: {"new": False, "original": True})
    monkeypatch.setattr(gp_eval, "development_build_id", lambda: "mock")
    monkeypatch.setattr(gp_eval, "configured_codex_model", lambda: "remote")
    monkeypatch.setattr(
        gp_eval, "get_local_llm", lambda: SimpleNamespace(require_ollama=lambda: "local")
    )
    monkeypatch.setattr(gp_eval, "get_development_settings", lambda: SimpleNamespace(logging=None))
    monkeypatch.setattr(gp_eval, "get_llm_log_directory", lambda _: tmp_path)
    monkeypatch.setattr(gp_eval, "iter_history", lambda _: iter(()))
    for name in ("run_development", "gp_checks", "get_development_task", "prepare", "command"):
        monkeypatch.setattr(gp_eval, name, Mock(side_effect=AssertionError(name)))


def test_request_is_bound_once_to_exact_copy_provider_and_prompt(tmp_path: Path) -> None:
    bind = gp_scope.bind_gp_request
    root = tmp_path / "copy"
    assert not bind(GP_TASK.prompt, _RID, "gemma", execute=True)
    with pytest.raises(ValueError), gp_scope.gp_trial(tmp_path, "gemma"):
        pytest.fail("根目录不符")
    with gp_scope.gp_trial(root, "gemma"):
        with pytest.raises(ValueError), gp_scope.gp_trial(root, "gemma"):
            pytest.fail("禁止嵌套")
        for text, rid, provider, execute in (
            (GP_TASK.prompt + " ", _RID, "gemma", True),
            (GP_TASK.prompt, _RID, "gemma", False),
            (GP_TASK.prompt, "", "gemma", True),
            (GP_TASK.prompt, _RID, "codex", True),
        ):
            with pytest.raises(ValueError):
                bind(text, rid, provider, execute=execute)
        assert bind(GP_TASK.prompt, _RID, "gemma", execute=True)
        assert gp_scope.gp_root(_RID, "gemma") == root
        assert gp_scope.gp_root(_OTHER, "gemma") is None
        assert gp_scope.gp_root(_RID, "codex") is None
        with patch.object(gp_scope, "evaluation_root", return_value=tmp_path):
            assert gp_scope.gp_root(_RID, "gemma") is None
        with pytest.raises(ValueError):
            bind(GP_TASK.prompt, _OTHER, "gemma", execute=True)
        previous = copy_context()
    assert previous.run(gp_scope.gp_root, _RID, "gemma") is None
    with pytest.raises(ValueError):
        previous.run(bind, GP_TASK.prompt, _OTHER, "gemma", execute=True)
    assert gp_scope.gp_root(_RID, "gemma") is None


def test_workspace_is_reused_only_by_same_bound_gemma_request(tmp_path: Path) -> None:
    root = tmp_path / "copy"
    guard = Mock()
    with patch.object(gp_scope, "GPWorkspace", side_effect=[Mock(), Mock()]) as create:
        with gp_scope.gp_trial(root, "codex"):
            assert gp_scope.bind_gp_request(GP_TASK.prompt, _RID, "codex", execute=True)
            with pytest.raises(ValueError):
                gp_scope.gp_workspace(_RID, "mock", guard)
        with gp_scope.gp_trial(root, "gemma"):
            with pytest.raises(ValueError):
                gp_scope.gp_workspace(_RID, "mock", guard)
            assert gp_scope.bind_gp_request(GP_TASK.prompt, _RID, "gemma", execute=True)
            first = gp_scope.gp_workspace(_RID, "mock", guard)
            assert gp_scope.gp_workspace(_RID, "mock", guard) is first
            create.assert_called_once_with(root, "mock", guard)
            with pytest.raises(ValueError):
                gp_scope.gp_workspace(_OTHER, "mock", guard)
        with gp_scope.gp_trial(root, "gemma"):
            assert gp_scope.bind_gp_request(GP_TASK.prompt, _OTHER, "gemma", execute=True)
            assert gp_scope.gp_workspace(_OTHER, "mock", guard) is not first
        assert create.call_count == 2


@pytest.mark.parametrize(
    "args",
    [
        ("run", "--agent", "gemma"),
        ("run", "--execute"),
        ("run", "--agent", "unknown", "--execute"),
        ("grade",),
        ("grade", "--agent", "codex", "--execute"),
        ("prepare", "--execute"),
        ("report", "--agent", "gemma"),
    ],
)
def test_invalid_cli_stops_before_work(args: tuple[str, ...], tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as exc:
        _main(*args)
    assert exc.value.code == 2 and not (tmp_path / _NAME).exists()


def test_rejects_changed_materials_and_directory_traversal(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        _main("prepare", name="../gp-001-other")
    _main("prepare")
    with pytest.raises(FileExistsError):
        _main("prepare")
    (tmp_path / _NAME / "baseline.json").write_bytes(b"{}")
    for action, extra in (("run", ["--execute"]), ("grade", [])):
        with pytest.raises(ValueError):
            _main(action, "--agent", "gemma", *extra)


@pytest.fixture
def trial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    _main("prepare")
    result = SimpleNamespace(
        request_id=_RID, status="routed", intent="execution", breakdown=True, reuse_reviews=True
    )
    task = SimpleNamespace(
        request_id=_RID,
        is_evaluation=True,
        request=ChatRequest(text=GP_TASK.prompt),
        state=SimpleNamespace(dispatch_runs=(), repair_rounds=0),
    )

    def respond(text: str, *, agent: str, execute: bool) -> SimpleNamespace:
        assert gp_scope.bind_gp_request(text, _RID, agent, execute=execute)
        assert gp_scope.gp_root(_RID, agent) == tmp_path / "copy"
        return result

    monkeypatch.setattr(gp_eval, "prepare", Mock())
    monkeypatch.setattr(gp_eval, "delivery_gap", Mock(return_value=None))
    monkeypatch.setattr(gp_eval, "get_development_task", Mock(return_value=task))
    monkeypatch.setattr(gp_eval, "run_development", Mock(side_effect=respond))
    monkeypatch.setattr(gp_eval, "extract_patch", Mock(return_value=b"candidate"))
    monkeypatch.setattr(gp_eval, "command", Mock(return_value=b"test"))
    return SimpleNamespace(folder=tmp_path / _NAME, result=result, task=task)


@pytest.mark.parametrize(("provider", "model"), [("gemma", "local"), ("codex", "remote")])
@pytest.mark.parametrize("passed", [True, False])
def test_once_per_side_then_separate_grade(
    trial: SimpleNamespace, provider: str, model: str, passed: bool
) -> None:
    dest = trial.folder / provider
    with patch.object(gp_eval, "_publish") as publish:
        _main("run", "--agent", provider, "--execute")
        publish.assert_not_called()
    with pytest.raises(FileExistsError):
        _main("run", "--agent", provider, "--execute")
    assert not (dest / "checks.json").exists()
    receipt = dest / "receipt.json"
    data = json.loads(receipt.read_bytes())
    assert data["model"] == model and data["request_id"] == _RID
    assert data["input_tokens"] is None and data["output_tokens"] is None
    assert data["status"] == "pending"
    assert (dest / "public-tests.patch").read_bytes() == b"test"
    scores = {"original": passed, "new": True}
    with (
        patch.object(gp_eval, "gp_checks", return_value=scores) as checks,
        patch.object(gp_eval, "_publish") as publish,
    ):
        _main("grade", "--agent", provider)
        if provider == "gemma":
            publish.assert_called_once_with(trial.folder, GP_TASK)
        else:
            publish.assert_not_called()
    checks.assert_called_once_with(b"candidate", task=GP_TASK)
    assert json.loads((dest / "checks.json").read_bytes()) == scores
    assert json.loads(receipt.read_bytes())["status"] == ("resolved" if passed else "unresolved")
    with pytest.raises(ValueError):
        _main("grade", "--agent", provider)


def test_pending_attempts_cannot_form_a_report(trial: SimpleNamespace) -> None:
    with patch.object(gp_eval, "_direct", return_value=(50, 2)):
        for provider in ("gemma", "direct"):
            _main("run", "--agent", provider, "--execute")
    with pytest.raises(ValueError):
        _main("report")
    assert not list(trial.folder.glob("*.md"))


@pytest.mark.parametrize("fault", ["existing_checks", "blocked", "no_request", "wrong_side"])
def test_grade_requires_ungraded_pending_receipt(trial: SimpleNamespace, fault: str) -> None:
    _main("run", "--agent", "gemma", "--execute")
    dest = trial.folder / "gemma"
    receipt = dest / "receipt.json"
    checks = dest / "checks.json"
    if fault == "existing_checks":
        checks.write_bytes(b"{}")
    else:
        data = json.loads(receipt.read_bytes())
        if fault == "blocked":
            data["status"] = "blocked"
        elif fault == "wrong_side":
            data["side"] = "codex"
        else:
            data["request_id"] = None
        receipt.write_text(json.dumps(data), encoding="utf8")
    before = receipt.read_bytes()
    with pytest.raises(ValueError):
        _main("grade", "--agent", "gemma")
    assert receipt.read_bytes() == before
    if fault == "existing_checks":
        assert checks.read_bytes() == b"{}"
    else:
        assert not checks.exists()


@pytest.mark.parametrize("wrong_id", [None, _OTHER])
def test_unknown_request_is_never_looked_up(trial: SimpleNamespace, wrong_id: str | None) -> None:
    trial.result.request_id = wrong_id
    with patch.object(gp_eval, "get_development_task") as lookup:
        _main("run", "--agent", "gemma", "--execute")
    lookup.assert_not_called()
    data = json.loads((trial.folder / "gemma/receipt.json").read_bytes())
    assert data["request_id"] is None and "patch_sha256" not in data


def test_matching_id_without_binding_is_not_delivery(trial: SimpleNamespace) -> None:
    with (
        patch.object(gp_eval, "run_development", return_value=trial.result),
        patch.object(gp_eval, "get_development_task") as lookup,
    ):
        _main("run", "--agent", "codex", "--execute")
    lookup.assert_not_called()
    data = json.loads((trial.folder / "codex/receipt.json").read_bytes())
    assert data["request_id"] is None and "patch_sha256" not in data


@pytest.mark.parametrize(
    "fault",
    ["wrong_task", "scope", "prompt", "intent", "review", "paused", "gap", "empty", "tests"],
)
def test_no_gradeable_patch_without_delivery(trial: SimpleNamespace, fault: str) -> None:
    if fault == "wrong_task":
        trial.task.request_id = _OTHER
    if fault == "scope":
        trial.task.is_evaluation = False
    if fault == "prompt":
        trial.task.request = ChatRequest(text="其他任务")
    if fault == "intent":
        trial.result.intent = "discussion"
    if fault == "review":
        trial.result.reuse_reviews = None
    if fault == "paused":
        trial.result.status = "clarify"
    with (
        patch.object(gp_eval, "delivery_gap", return_value="missing" if fault == "gap" else None),
        patch.object(gp_eval, "extract_patch", return_value=b"" if fault == "empty" else b"code"),
        patch.object(gp_eval, "command", return_value=b"" if fault == "tests" else b"test"),
    ):
        _main("run", "--agent", "codex", "--execute")
    dest = trial.folder / "codex"
    assert not (dest / "candidate.patch").exists()
    assert "patch_sha256" not in json.loads((dest / "receipt.json").read_bytes())


def test_unconfirmed_result_saves_only_safe_error_receipt(trial: SimpleNamespace) -> None:
    with patch.object(gp_eval, "extract_patch", side_effect=ValueError("synthetic_private")):
        with pytest.raises(ValueError, match="synthetic_private"):
            _main("run", "--agent", "gemma", "--execute")
    raw = (trial.folder / "gemma/receipt.json").read_bytes()
    data = json.loads(raw)
    assert data["status"] == "error" and data["request_id"] == _RID
    assert b"synthetic_private" not in raw and "patch_sha256" not in data
    with pytest.raises(FileExistsError):
        _main("run", "--agent", "gemma", "--execute")


def test_grade_rejects_tampering_and_changed_suite(trial: SimpleNamespace) -> None:
    _main("run", "--agent", "gemma", "--execute")
    dest = trial.folder / "gemma"
    with patch.object(gp_eval, "gp_checks", return_value={"changed": True}):
        with pytest.raises(ValueError):
            _main("grade", "--agent", "gemma")
    (dest / "candidate.patch").write_bytes(b"other")
    with pytest.raises(ValueError):
        _main("grade", "--agent", "gemma")
    assert not (dest / "checks.json").exists()


@pytest.mark.parametrize("provider", ["direct", "gemma"])
@pytest.mark.parametrize("started", [True, False])
def test_elapsed_only_counts_started_calls_even_on_failure(
    trial: SimpleNamespace, provider: str, started: bool
) -> None:
    target = "_direct" if provider == "direct" else "run_development"
    with (
        patch.object(gp_eval, "perf_counter", side_effect=[2.0, 2.125]) as clock,
        patch.object(gp_eval, target if started else "prepare", side_effect=RuntimeError("异常")),
        pytest.raises(RuntimeError, match="异常"),
    ):
        _main("run", "--agent", provider, "--execute")
    data = json.loads((trial.folder / provider / "receipt.json").read_bytes())
    assert data["status"] == "error" and data["stages"] == []
    assert data["elapsed_ms"] == (125 if started else None)
    assert clock.call_count == (2 if started else 0)


def _chain(role: Role | None = None) -> list[SimpleNamespace]:
    return [
        SimpleNamespace(
            request_id=_RID, role=role, event=event, input_tokens=12, output_tokens=3, elapsed_ms=17
        )
        for event in (
            "agent.started" if role else "intent.started",
            "turn.started",
            "turn.completed",
            "chain.completed",
        )
    ]


@pytest.mark.parametrize(
    "fault", ["none", "missing_intent", "missing_agent", "wrong_role", "no_start", "no_end"]
)
def test_stages_require_complete_chains_matching_dispatch(
    trial: SimpleNamespace, fault: str
) -> None:
    role = Role.TEST_ENGINEER
    trial.task.state.dispatch_runs = (SimpleNamespace(role=role, phase="test"),)
    intent = _chain()
    agent = _chain(Role.CODE_REVIEWER if fault == "wrong_role" else role)
    if fault == "missing_intent":
        intent.clear()
    if fault == "missing_agent":
        agent.clear()
    if fault == "no_start":
        agent.pop(0)
    if fault == "no_end":
        agent.pop()
    with patch.object(gp_eval, "iter_history", return_value=intent + agent):
        _main("run", "--agent", "gemma", "--execute")
    data = json.loads((trial.folder / "gemma/receipt.json").read_bytes())
    if fault == "none":
        assert [row["phase"] for row in data["stages"]] == ["intent", "test"]
        assert data["input_tokens"] == 24 and data["output_tokens"] == 6
    else:
        assert data["stages"] == []
        assert data["input_tokens"] is None and data["output_tokens"] is None


@pytest.mark.parametrize("fault", ["no_start", "no_end", "failed", "swapped", "chain_failed"])
def test_incomplete_turns_cannot_form_totals(trial: SimpleNamespace, fault: str) -> None:
    events = _chain()
    start, end = _chain()[1:3]
    if fault == "chain_failed":
        events[-1].event = "chain.failed"
    else:
        if fault == "failed":
            end.event = "turn.failed"
        events[-1:-1] = {
            "no_start": [end],
            "no_end": [start],
            "failed": [start, end],
            "swapped": [end, start],
        }[fault]
    with patch.object(gp_eval, "iter_history", return_value=events):
        _main("run", "--agent", "gemma", "--execute")
    data = json.loads((trial.folder / "gemma/receipt.json").read_bytes())
    assert data["input_tokens"] is None and data["output_tokens"] is None
    assert data["stages"][0]["responses"] is None


def test_missing_task_cannot_confirm_full_coverage(trial: SimpleNamespace) -> None:
    with (
        patch.object(gp_eval, "get_development_task", return_value=None),
        patch.object(gp_eval, "iter_history", return_value=_chain()),
    ):
        _main("run", "--agent", "gemma", "--execute")
    data = json.loads((trial.folder / "gemma/receipt.json").read_bytes())
    assert data["status"] == "blocked" and data["stages"] == []
    assert data["input_tokens"] is None and data["output_tokens"] is None


def test_stages_do_not_mix_requests_or_guess_cache_when_usage_differs() -> None:
    events = [
        *_chain(),
        SimpleNamespace(
            request_id=_OTHER, event="turn.completed", input_tokens=99, output_tokens=8
        ),
        SimpleNamespace(request_id=_RID, event="agent.started", role=Role.TEST_ENGINEER),
        SimpleNamespace(request_id=_RID, event="tool.started", role=Role.TEST_ENGINEER),
        SimpleNamespace(request_id=_RID, event="turn.started", role=Role.TEST_ENGINEER),
        SimpleNamespace(
            request_id=_RID,
            event="turn.completed",
            role=Role.TEST_ENGINEER,
            input_tokens=15,
            output_tokens=None,
        ),
        SimpleNamespace(
            request_id=_RID, event="chain.failed", role=Role.TEST_ENGINEER, elapsed_ms=40
        ),
    ]
    meter = TurnMeter("intent")
    total = dict(inputTokens=40, cachedInputTokens=10, outputTokens=3)
    meter.observe("thread/tokenUsage/updated", {"tokenUsage": {"total": total}})
    with (
        patch.object(gp_eval, "iter_history", return_value=events),
        patch.object(gp_eval, "get_development_task", return_value=None),
    ):
        intent, test = gp_eval._stages(_RID, "gemma", [])
        codex, _ = gp_eval._stages(_RID, "codex", [meter])
    assert intent["input_tokens"] == 12 and intent["responses"] == 1
    assert test["tools"] == 1 and test["input_tokens"] is None
    assert codex["responses"] is None and codex["cached_input_tokens"] is None


def test_direct_uses_jp_runner_without_workbench(trial: SimpleNamespace) -> None:
    dest = trial.folder / "direct"
    with (
        patch.object(gp_eval, "_direct", return_value=(50, 2)) as direct,
        patch.object(gp_eval, "run_development", side_effect=AssertionError("禁止工作台分派")),
    ):
        _main("run", "--agent", "direct", "--execute")
    direct.assert_called_once_with(GP_TASK, trial.folder.parent / "copy")
    data = json.loads((dest / "receipt.json").read_bytes())
    assert data["request_id"] is None and data["side"] == "direct"
    assert data["input_tokens"] == 50 and data["output_tokens"] == 2
    assert data["stages"][0]["role"] == "direct"
    with patch.object(gp_eval, "gp_checks", return_value={"original": True, "new": True}):
        _main("grade", "--agent", "direct")
    assert json.loads((dest / "receipt.json").read_bytes())["status"] == "resolved"


def test_limit_task_scope_and_providers(tmp_path: Path) -> None:
    root = tmp_path / "copy"
    with gp_scope.gp_trial(root, "gemma", GP_LIMIT_TASK):
        with pytest.raises(ValueError):
            gp_scope.bind_gp_request(GP_TASK.prompt, _RID, "gemma", execute=True)
        assert gp_scope.bind_gp_request(GP_LIMIT_TASK.prompt, _RID, "gemma", execute=True)
        assert gp_scope.gp_task(_RID) == GP_LIMIT_TASK
        assert gp_scope.gp_task(_OTHER) is None
    assert gp_scope.gp_task(_RID) is None
    name = "gp-002-isolated"
    _main("prepare", name=name)
    with pytest.raises(SystemExit):
        _main("run", "--agent", "codex", "--execute", name=name)
    assert gp_eval._identity(GP_TASK) != gp_eval._identity(GP_LIMIT_TASK)


@pytest.mark.parametrize(
    "args",
    [
        ("prepare",),
        ("report",),
        ("grade", "--agent", "gemma"),
        ("run", "--agent", "gemma"),
        ("run", "--agent", "direct", "--execute"),
    ],
)
def test_assist_requires_explicit_gemma_run(args: tuple[str, ...], tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        _main(*args, "--assist-padding", name="gp-002-assist")
    assert not (tmp_path / "gp-002-assist").exists()


def test_padding_assist_is_scoped_to_gp002_gemma(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        _main("run", "--agent", "gemma", "--execute", "--assist-padding")
    for task, provider in ((GP_TASK, "gemma"), (GP_LIMIT_TASK, "codex")):
        with (
            pytest.raises(ValueError, match="空白断言辅助"),
            gp_scope.gp_trial(tmp_path / "copy", provider, task, assist_padding=True),
        ):
            pytest.fail("不允许其他题目或模型开启辅助")


@pytest.mark.parametrize("enabled", [True, False])
def test_assist_initializes_separate_counters_and_preserves_receipt(
    trial: SimpleNamespace, enabled: bool
) -> None:
    name = "gp-002-assist"
    _main("prepare", name=name)
    trial.task.request = ChatRequest(text=GP_LIMIT_TASK.prompt)
    result: SimpleNamespace = trial.result

    def respond(text: str, *, agent: str, execute: bool) -> SimpleNamespace:
        assert gp_scope.bind_gp_request(text, _RID, agent, execute=execute)
        stats = gp_scope.limit_scope(_RID).diagnostics
        assert (
            stats.developer_padding_fixes == stats.tester_padding_fixes == (0 if enabled else None)
        )
        if enabled:
            stats.developer_padding_fixes = 2
        return result

    with patch.object(gp_eval, "run_development", side_effect=respond):
        _main(
            "run",
            "--agent",
            "gemma",
            "--execute",
            *(["--assist-padding"] if enabled else []),
            name=name,
        )
    path = trial.folder.parent / name / "gemma/receipt.json"
    stats = json.loads(path.read_bytes())["diagnostics"]
    assert stats["developer_padding_fixes"] == (2 if enabled else None)
    assert stats["tester_padding_fixes"] == (0 if enabled else None)
    with pytest.raises(ValueError):
        gp_scope.limit_scope(_RID)


def test_other_case_cannot_be_graded(trial: SimpleNamespace) -> None:
    _main("run", "--agent", "gemma", "--execute")
    path = trial.folder / "gemma/receipt.json"
    value = json.loads(path.read_bytes())
    value["task_id"] = GP_LIMIT_TASK.id
    path.write_text(json.dumps(value), encoding="utf8")
    with pytest.raises(ValueError, match="补丁与回执"):
        _main("grade", "--agent", "gemma")


def test_limit_direct_with_jp_meter(trial: SimpleNamespace) -> None:
    from workbench.logger.swe_usage import start_meter

    def direct(task: object, root: Path) -> tuple[int, int]:
        assert task == GP_LIMIT_TASK
        meter = start_meter("direct", "mock")
        assert meter is not None
        total = dict(inputTokens=23, cachedInputTokens=12, outputTokens=3)
        meter.observe("thread/tokenUsage/updated", {"tokenUsage": {"total": total}})
        return (23, 3)

    name = "gp-002-meter"
    _main("prepare", name=name)
    with (
        patch.object(gp_eval, "_direct", side_effect=direct),
        patch.object(gp_eval, "run_development", side_effect=AssertionError("禁止分派")),
    ):
        _main("run", "--agent", "direct", "--execute", name=name)
    dest = trial.folder.parent / name / "direct"
    data = json.loads((dest / "receipt.json").read_bytes())
    assert data["task_id"] == "GP-002" and data["request_id"] is None
    assert data["stages"][0]["cached_input_tokens"] == 12
    assert json.loads((dest / "metrics.json").read_bytes())["stages"][0]["input_tokens"] == 23
    with patch.object(gp_eval, "gp_checks", return_value={"original": True, "new": True}) as check:
        _main("grade", "--agent", "direct", name=name)
    check.assert_called_once_with(b"candidate", task=GP_LIMIT_TASK)


def test_unconfirmed_assist_is_labelled_without_inventing_counts(trial: SimpleNamespace) -> None:
    name = "gp-002-unconfirmed"
    _main("prepare", name=name)
    with (
        patch.object(gp_eval, "run_development", return_value=SimpleNamespace(request_id=None)),
        patch.object(gp_eval, "_publish") as publish,
    ):
        _main("run", "--agent", "gemma", "--execute", "--assist-padding", name=name)
    folder = trial.folder.parent / name
    publish.assert_called_once_with(folder, GP_LIMIT_TASK)
    data = json.loads((folder / "gemma/receipt.json").read_bytes())
    assert data["status"] == "error" and data["assist_padding"] and "diagnostics" not in data
    _main("report", name=name)
    report = (folder / "report.md").read_text(encoding="utf8")
    assert "不计为 Gemma 独立完成" in report and "空白断言修正次数 · 开发 | —" in report
