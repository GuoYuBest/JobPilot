"""独占定位从显式评测入口到最终角色输入的离线边界。"""

import sys
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import ValidationError

from backend.config import DevelopmentSettings, get_development_settings
from workbench.agents import Role, role_agents
from workbench.context import role_evidence as evidence
from workbench.context.context_compression import (
    ChangeRead,
    ContextCompressionError,
    fit_role_material,
)
from workbench.context.project_context import ProjectContext
from workbench.context.source_context import build_source_context, render_role_evidence
from workbench.evaluation import swe_archive, swe_compare, swe_eval, swe_trial, trial_metrics
from workbench.evaluation.swe_dataset import TASKS, Task
from workbench.logger import retrieval_metrics
from workbench.models import codex_model, query_features
from workbench.models.codex_process import CodexCall
from workbench.models.codex_workspace import evaluation_workspace
from workbench.retrieval import semantic_rank
from workbench.retrieval.code_index import Symbol
from workbench.retrieval.project_ranking import retrieval_session
from workbench.tools.evidence_gate import ReadGate
from workbench.tools.evidence_scope import current_evidence, use_evidence
from workbench.tools.read_metrics import current_read_requests, measure_read_requests
from workbench.tools.retrieval_scope import SourceEvidence, runtime_task_scope
from workbench.workflow.intent.task_state import MonitoringInterruptedError, TaskCancelledError

_FILE = "workbench/context/invoice.py"
_TASK = f"在 {_FILE} 的 Invoice 增加字段。"
_SOURCE = "class Invoice:\n    count: int\n\ndef store():\n    return Invoice()\n"
_CHOICES = '{"planning":[2],"development":[],"testing":[2],"review":[2]}'
_PM = Role.PROJECT_MANAGER
_DEV = Role.BACKEND_DEVELOPER
_STORE = "workbench/context/archive.py"
_LOAD = _STORE + ":load"
_SAVE = _STORE + ":save"
_ARCHIVE = (
    "from workbench.context.invoice import Invoice\n"
    "def load():\n    return Invoice()\n"
    "def save(row):\n    return row.export()\n"
)


@pytest.fixture
def model_calls(monkeypatch: pytest.MonkeyPatch) -> Mock:
    monkeypatch.setattr(evidence, "get_request_id", lambda: "rid")
    monkeypatch.setattr(evidence, "is_request_tracked", lambda rid: rid == "rid")
    monkeypatch.setattr(evidence, "check_cancellation", lambda _: None)
    scores = Mock()
    scores.scores.return_value = [1.0, 1.0]
    monkeypatch.setattr(semantic_rank, "open_ranker", lambda: nullcontext(scores))
    calls = Mock(side_effect=["[1]", _CHOICES])
    monkeypatch.setattr(query_features, "_invoke_gemma", calls)
    monkeypatch.setattr(evidence, "load_sources", lambda *a, **kw: {_FILE: _SOURCE})
    return calls


def test_prompt_selection_once_per_trial_and_current_source_per_role(model_calls: Mock) -> None:
    settings = get_development_settings().model_copy(
        update={
            "enabled": True,
            "agent_provider": "codex",
            "standard_tools": True,
            "project_retrieval": "gemma_code",
        }
    )
    settings = settings.model_copy(
        update={"context": settings.context.model_copy(update={"enabled": False})}
    )
    sources = {_FILE: _SOURCE}
    with (
        evaluation_workspace("gpt-test", runtime_policy=True) as root,
        use_evidence(root, _TASK, _TASK) as scope,
        retrieval_session(_TASK, "gemma_code"),
        runtime_task_scope(root, _TASK, _TASK),
        patch.object(evidence, "load_sources", side_effect=lambda *a, **kw: sources.copy()),
        patch.object(role_agents, "load_project_documents", return_value=["项目规则", "测试说明"]),
        patch.object(role_agents, "code_guidance", side_effect=AssertionError),
        patch.object(codex_model, "is_current_request", return_value=True),
        patch.object(codex_model, "is_request_tracked", return_value=True),
        patch.object(codex_model, "resolve_codex_cli", return_value="codex"),
        patch.object(CodexCall, "invoke", return_value="ok") as invoke,
        measure_read_requests(track_coverage=True) as sample,
    ):
        stages: tuple[tuple[role_agents.RolePhase, Role], ...] = (
            ("document", _PM),
            ("breakdown", _PM),
            ("task", Role.BACKEND_DEVELOPER),
            ("test", Role.TEST_ENGINEER),
            ("review", Role.CODE_REVIEWER),
        )
        for phase, role in stages:
            if phase == "test":
                sources[_FILE] = "\n" + _SOURCE.replace("count: int", "count: float")
            model = codex_model.CodexChatModel(settings=settings, role=role, cache=False)
            role_agents.invoke_role(
                role_agents._create_role_agent(role, model),
                text=_TASK,
                history=[],
                material=None,
                context=ProjectContext(root=root, workbench=True),
                request_id="test",
                phase=phase,
                execution_role=role if phase in ("task", "test") else None,
            )
            prompt = invoke.call_args.kwargs["prompt"]
            assert all(
                x not in prompt
                for x in ("search_code", "inspect_code", "find_symbol", "find_references")
            )
            assert ("class Invoice" in prompt) == (phase != "breakdown")
            if phase == "breakdown":
                continue
            assert ("def store" in prompt) == (phase != "task")
            assert (_FILE + ":store" in scope.known) == (phase != "task")
            if phase in ("test", "review"):
                assert "Invoice L2-3" in prompt and "count: float" in prompt
                assert "count: int" not in prompt
        assert model_calls.call_count == 2
        assert len(invoke.call_args_list) == 5
        assert sample.coverage()[_DEV.value].initial == {"full": 1}
        assert sample.coverage()[_PM.value].initial == {"full": 2}
        assert sample.coverage()[Role.TEST_ENGINEER.value].requests == {}
        with (
            patch.object(codex_model, "build_source_context", return_value=""),
            pytest.raises(ContextCompressionError),
        ):
            role_agents.invoke_role(
                role_agents._create_role_agent(
                    _PM, codex_model.CodexChatModel(settings=settings, role=_PM, cache=False)
                ),
                text=_TASK,
                history=[],
                material=None,
                context=ProjectContext(root=root, workbench=True),
                request_id="test",
                phase="document",
                execution_role=None,
            )
        assert invoke.call_count == 5
    assert current_evidence() is None


def test_exclusive_coverage_matches_current_numbered_material(tmp_path: Path) -> None:
    primary = Symbol(_FILE + ":Invoice", 1, 2, "class Invoice:\n    count: int", "")
    partial = Symbol(_LOAD, 5, 6, 'def load():\n    return "hidden"', "")
    position = Symbol(_SAVE, 8, 8, "def save(): pass  # hidden", "")
    entries: list[tuple[str, int, int, str]] = []
    with (
        use_evidence(tmp_path, _TASK, _TASK) as scope,
        patch.object(
            evidence,
            "role_sources",
            return_value=SourceEvidence(excerpts=(primary, partial, position)),
        ),
    ):
        text = build_source_context(
            tmp_path, "task", role=_DEV, locations=(_SAVE + "@999",), coverage=entries
        )
        assert entries == [
            (primary.name, 1, 2, "full"),
            (_LOAD, 5, 6, "partial"),
            (_SAVE, 8, 8, "coordinate"),
        ]
        assert "代码2,3未完整展示" in text and "read_batch" in text and "省略 L6-6" in text
        assert "代码3 " + _SAVE in text and "hidden" not in text and "999" not in text
        assert len(text) <= 1800 and scope.known == {primary.name, _LOAD, _SAVE}
        assert not build_source_context(tmp_path, "task", role=_DEV, limit=20)
        assert not scope.known


def test_exclusive_reserves_short_case_and_bound_call_with_long_primary(tmp_path: Path) -> None:
    def make(name: str, code: str) -> Symbol:
        return Symbol(name, 1, code.count("\n") + 1, code, "")

    primary = make(
        _FILE + ":Invoice", "class Invoice:\n" + "    value: int\n" * 110 + "    end: int"
    )
    helper = make("tests/test_invoice.py:factory", "def factory():\n    return Invoice()")
    case = make(
        "tests/test_invoice.py:test_invoice",
        "def test_invoice():\n" + "    assert factory().value == 1\n" * 9 + "    assert Invoice()",
    )
    entries: list[tuple[str, int, int, str]] = []
    with (
        use_evidence(tmp_path, _TASK, _TASK),
        patch.object(
            evidence, "role_sources", return_value=SourceEvidence(excerpts=(primary, helper, case))
        ),
    ):
        text = build_source_context(
            tmp_path, "test", role=Role.TEST_ENGINEER, coverage=entries, limit=1080
        )
    assert len(text) <= 1080 and "class Invoice" in text and "省略" in text
    assert (case.name, case.start, case.end, "full") in entries
    assert "11:     assert Invoice()" in text
    assert "代码1未完整展示" in text


def test_long_case_preserves_assertions_and_bound_call_without_leaking_strings() -> None:
    primary = Symbol(_LOAD, 1, 1, "def load(): pass", "")
    lines = [
        "def test_load():",
        "    assert before.valid",
        '    assert before.note == "private"',
        *(["    prepare()"] * 26),
        "    record = load()",
        *(["    followup()"] * 24),
        "    assert record.valid",
    ]
    case = Symbol(
        "tests/test_archive.py:test_load",
        1,
        len(lines),
        "\n".join(lines),
        "",
        call_lines=((_LOAD, 30),),
    )
    source = SourceEvidence(excerpts=(primary, case))
    text = render_role_evidence(source, "test", Role.TEST_ENGINEER, hints={}, rows={}, limit=600)
    assert len(text) <= 600 and "private" not in text
    assert "2:     assert before.valid" in text and "55:     assert record.valid" in text
    assert "省略 L3-29\n30:     record = load()" in text and "省略 L31-54" in text
    changed = render_role_evidence(
        source, "test", Role.TEST_ENGINEER, hints={case.name: (43, "")}, rows={}, limit=600
    )
    assert "43:     followup()" in changed and "private" not in changed


def test_review_includes_safe_guard_before_call_and_preserves_call_on_overflow() -> None:
    primary = Symbol(_LOAD, 1, 1, "def load(): pass", "")
    for condition in ("ready", "ready" * 100, '"hidden"'):
        code = "def save():\n" + "    prepare()\n" * 40 + f"    if {condition}:\n        load()"
        caller = Symbol(_SAVE, 1, 43, code, "", call_lines=((_LOAD, 43),))
        text = render_role_evidence(
            SourceEvidence(excerpts=(primary, caller)),
            "review",
            Role.CODE_REVIEWER,
            hints={},
            rows={},
            limit=520,
        )
        assert len(text) <= 520 and "43:         load()" in text and "hidden" not in text
        assert ("42:     if ready:" in text) == (condition == "ready")


def test_verified_planning_handoff_is_visible_and_readable(
    tmp_path: Path, model_calls: Mock
) -> None:
    sources = {_FILE: _SOURCE, _STORE: _ARCHIVE}
    with (
        use_evidence(tmp_path, _TASK, _TASK) as scope,
        retrieval_session(_TASK, "gemma_code"),
        runtime_task_scope(tmp_path, _TASK, _TASK),
        patch.object(evidence, "load_sources", side_effect=lambda *a, **kw: sources.copy()),
    ):
        assert _LOAD in build_source_context(tmp_path, "document", role=_PM)
        assert _LOAD not in build_source_context(tmp_path, "task", role=_DEV)
        assert _LOAD not in scope.known
        sources[_STORE] = "\n" + _ARCHIVE
        text = build_source_context(tmp_path, "task", role=_DEV, locations=(_LOAD + "@2", _LOAD))
        assert text.count(_LOAD + " L3-4") == 1 and len(text) <= 1800
        gate = ReadGate(scope, _DEV, frozenset())
        assert gate.first_denial([_LOAD, _STORE + ":3-4"]) is None
        assert gate.first_denial([_SAVE]) == "unlisted_symbol"
        sources[_STORE] = _ARCHIVE.replace("return Invoice()", "return None")
        assert _LOAD not in build_source_context(tmp_path, "repair", role=_DEV, locations=(_LOAD,))
        assert _LOAD not in scope.known
        assert model_calls.call_count == 2


@pytest.mark.parametrize(
    ("answer", "accepted"),
    [("[1,2]", {_LOAD, _SAVE}), ("[1]", {_LOAD}), ("[2]", set()), ("[]", set())],
)
def test_supplement_requires_selected_link_and_current_visible_handoff(
    tmp_path: Path, model_calls: Mock, answer: str, accepted: set[str]
) -> None:
    other = "workbench/context/unrelated.py"
    sources = {_FILE: _SOURCE, _STORE: _ARCHIVE, other: "def other(): pass\n"}
    model_calls.side_effect = [
        "[1]",
        _CHOICES.replace("[2]", "[]"),
        answer,
    ]
    locations = (
        _SAVE + "@999",
        _LOAD + "@999",
        other + ":other",
        _STORE + ":unknown",
        "not a location",
    )
    with (
        use_evidence(tmp_path, _TASK, _TASK) as scope,
        retrieval_session(_TASK, "gemma_code"),
        runtime_task_scope(tmp_path, _TASK, _TASK),
        patch.object(evidence, "load_sources", side_effect=lambda *a, **kw: sources.copy()),
    ):
        build_source_context(tmp_path, "document", role=_PM, locations=locations)
        assert scope.known == {_FILE + ":Invoice"} and model_calls.call_count == 2
        for phase, role in [
            ("task", _DEV),
            ("test", Role.TEST_ENGINEER),
            ("review", Role.CODE_REVIEWER),
        ]:
            text = build_source_context(tmp_path, phase, role=role, locations=locations)
            assert scope.known == {_FILE + ":Invoice", *accepted}
            assert all(key in text for key in scope.known) and "999" not in text
        assert model_calls.call_count == 3
        cards = model_calls.call_args.args[1]
        assert _LOAD in cards and _SAVE in cards and other not in cards and "999" not in cards
        build_source_context(tmp_path, "repair", role=_DEV)
        assert scope.known == {_FILE + ":Invoice"}
        sources[_STORE] = _ARCHIVE.replace("row.export()", "None")
        build_source_context(tmp_path, "repair", role=_DEV, locations=locations)
        assert _SAVE not in scope.known
        assert model_calls.call_count == 3


@pytest.mark.parametrize("failure", ["snapshot", "invalid", "monitor", "cancel"])
def test_interrupted_handoff_never_grants_or_repeats(
    tmp_path: Path, model_calls: Mock, failure: str
) -> None:
    sources = {_FILE: _SOURCE, _STORE: _ARCHIVE}
    with (
        use_evidence(tmp_path, _TASK, _TASK) as scope,
        retrieval_session(_TASK, "gemma_code"),
        runtime_task_scope(tmp_path, _TASK, _TASK),
        patch.object(evidence, "load_sources", side_effect=lambda *a, **kw: sources.copy()),
    ):
        build_source_context(tmp_path, "document", role=_PM)

        def select(*args: object) -> str:
            if failure == "snapshot":
                sources[_STORE] += "\n"
            return "[9]" if failure == "invalid" else "[1]"

        model_calls.side_effect = select
        errors = {"monitor": MonitoringInterruptedError, "cancel": TaskCancelledError}
        with (
            patch.object(
                evidence, "is_request_tracked", side_effect=[True, failure != "monitor", True]
            ),
            patch.object(
                evidence,
                "check_cancellation",
                side_effect=[None, TaskCancelledError() if failure == "cancel" else None, None],
            ),
            pytest.raises(errors.get(failure, ContextCompressionError)),
        ):
            build_source_context(tmp_path, "task", role=_DEV, locations=(_SAVE,))
        assert not scope.known and scope.supplement == {}
        assert model_calls.call_count == 3


@pytest.mark.parametrize("failure", ["empty", "wrong", "invalid", "changed", "unbound"])
def test_failed_selection_never_falls_back_or_retries(
    tmp_path: Path, model_calls: Mock, failure: str
) -> None:
    if failure == "empty":
        model_calls.side_effect = ["[]"]
    elif failure == "wrong":
        model_calls.side_effect = ["[2]"]
    elif failure == "invalid":
        model_calls.side_effect = ["[1]", "{}"]
    sources = [{_FILE: _SOURCE}, {_FILE: _SOURCE + "\n"}, {_FILE: _SOURCE}]
    with (
        use_evidence(tmp_path, _TASK, _TASK),
        retrieval_session(_TASK, "gemma_code"),
        runtime_task_scope(tmp_path, _TASK, _TASK) if failure != "unbound" else nullcontext(),
        patch.object(evidence, "load_sources", side_effect=sources),
    ):
        for _ in range(2):
            with pytest.raises(ContextCompressionError):
                build_source_context(tmp_path, "document", role=_PM)
        assert (
            model_calls.call_count
            == {"empty": 1, "wrong": 1, "invalid": 2, "changed": 2, "unbound": 0}[failure]
        )


@pytest.mark.parametrize("after", [1, 2])
def test_gemma_receipt_monitor_failure_stops_selection(
    tmp_path: Path, model_calls: Mock, after: int
) -> None:
    with (
        use_evidence(tmp_path, _TASK, _TASK) as scope,
        retrieval_session(_TASK, "gemma_code"),
        runtime_task_scope(tmp_path, _TASK, _TASK),
        retrieval_metrics.measure_trial_attempts(runtime=True) as attempts,
        patch.object(retrieval_metrics, "get_request_id", return_value="rid"),
        patch.object(retrieval_metrics, "is_current_request", return_value=True),
        patch.object(retrieval_metrics, "log_event") as log,
        patch.object(evidence, "is_request_tracked", side_effect=lambda _: log.call_count < after),
        pytest.raises(MonitoringInterruptedError),
    ):
        build_source_context(tmp_path, "document", role=_PM)
    assert model_calls.call_count == after
    assert attempts == [("rid", "locate")] * after
    assert not scope.known and not scope.choices and not scope.primary


@pytest.mark.parametrize(
    ("terms", "pick"), [("[]", "[1]"), ('["unknown"]', "[1]"), ('["store"]', "[2]")]
)
def test_forced_keywords_only_reorder_verified_candidates_once(
    tmp_path: Path, model_calls: Mock, terms: str, pick: str
) -> None:
    model_calls.side_effect = [terms, pick, _CHOICES]
    with (
        use_evidence(tmp_path, _TASK, _TASK, force_gemma=True) as scope,
        retrieval_session(_TASK, "gemma_code"),
        runtime_task_scope(tmp_path, _TASK, _TASK),
        retrieval_metrics.measure_trial_attempts(runtime=True) as attempts,
        patch.object(retrieval_metrics, "get_request_id", return_value="rid"),
        patch.object(retrieval_metrics, "is_current_request", return_value=True),
        patch.object(retrieval_metrics, "log_event"),
    ):
        for role, phase in ((_PM, "document"), (_DEV, "task")):
            assert "class Invoice" in build_source_context(tmp_path, phase, role=role)
        assert scope.primary == (_FILE + ":Invoice",)
        assert scope.candidates == {_FILE + ":Invoice", _FILE + ":store"}
    assert model_calls.call_args_list[0].args[:2] == (query_features._CODE_PROMPT, _TASK)
    assert attempts == [("rid", "keywords"), ("rid", "locate"), ("rid", "locate")]


@pytest.mark.parametrize("replies", [['["../archive.py"]'], ['["store"]', "[1]"]])
def test_forced_keywords_cannot_bypass_failure_or_named_target(
    tmp_path: Path, model_calls: Mock, replies: list[str]
) -> None:
    model_calls.side_effect = replies
    with (
        use_evidence(tmp_path, _TASK, _TASK, force_gemma=True) as scope,
        retrieval_session(_TASK, "gemma_code"),
        runtime_task_scope(tmp_path, _TASK, _TASK),
    ):
        for _ in range(2):
            with pytest.raises(ContextCompressionError):
                build_source_context(tmp_path, "document", role=_PM)
        assert model_calls.call_count == len(replies)
        assert not scope.primary and not scope.known and not scope.choices


@pytest.mark.parametrize(("force_gemma", "calls"), [(False, 0), (True, 0), (True, 1)])
def test_cancellation_before_or_after_keywords_stops_selection(
    tmp_path: Path, model_calls: Mock, force_gemma: bool, calls: int
) -> None:
    model_calls.side_effect = ["[]"]
    with (
        use_evidence(tmp_path, _TASK, _TASK, force_gemma=force_gemma),
        retrieval_session(_TASK, "gemma_code"),
        runtime_task_scope(tmp_path, _TASK, _TASK),
        patch.object(
            evidence,
            "check_cancellation",
            side_effect=[None] * (1 + calls) + [TaskCancelledError("模拟取消")],
        ),
        pytest.raises(TaskCancelledError),
    ):
        build_source_context(tmp_path, "document", role=_PM)
    assert model_calls.call_count == calls


@pytest.mark.parametrize("source", ["", "&" * 100])
def test_changes_alone_cannot_replace_required_evidence(source: str) -> None:
    def fit(required: bool) -> tuple[str, int, int] | None:
        return fit_role_material(
            [SystemMessage(content="rules"), HumanMessage(content="task")],
            prefix="",
            prompt="task",
            schema="",
            budget=150,
            from_original=True,
            changes=lambda _: ChangeRead("changes"),
            sources=lambda *_: source,
            require_sources=required,
        )

    assert fit(False)
    assert fit(True) is None


@pytest.mark.parametrize("task", TASKS, ids=lambda task: task.id)
@pytest.mark.parametrize("forced", [False, True])
def test_experiment_is_opt_in_and_archives_only_reasons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, task: Task, forced: bool
) -> None:
    dest = tmp_path / f"{task.id}-platform"
    settings = DevelopmentSettings(standard_tools=True, project_retrieval="gemma_code")
    monkeypatch.setattr(swe_trial, "get_development_settings", lambda: settings)
    monkeypatch.setattr(trial_metrics, "get_development_settings", lambda: settings)
    monkeypatch.setattr(swe_trial, "base_commit", lambda _: "base")
    monkeypatch.setattr(swe_trial, "prepare", lambda *_: None)
    monkeypatch.setattr(swe_trial, "get_development_task", lambda _: None)
    monkeypatch.setattr(swe_trial, "_tokens", lambda *_: (0, 0))

    def run(prompt: str, *, execute: bool) -> SimpleNamespace:
        scope = current_evidence()
        assert (
            scope
            and scope.prompt == prompt == task.prompt
            and scope.change_request == task.change_request
            and scope.force_gemma is forced
            and scope.production_paths == (task.production_paths if task.id != "JP-001" else ())
            and execute
        )
        assert scope.reference_path == (
            "workbench/monitor/backend/quiz_api.py" if task.id == "JP-002" else None
        )
        reads = current_read_requests()
        assert reads and reads.track_coverage
        reads.start_context(_PM, [(_LOAD, 1, 2, "full")])
        scope.record_denial(_PM, "unlisted_symbol")
        return SimpleNamespace(request_id="rid", intent="execution", roles=[], status="blocked")

    monkeypatch.setattr(swe_trial, "run_development", run)
    original = settings
    digest = trial_metrics.Conditions.capture("gemma_only", True).settings_digest
    for field in ("b", "d", "e", "f"):
        stages = original.gemma_stages.model_copy(update={field: False})
        settings = original.model_copy(update={"gemma_stages": stages})
        assert trial_metrics.Conditions.capture("gemma_only", True).settings_digest != digest
        with pytest.raises(ValueError, match="须开启"):
            swe_trial.attempt(
                task, "base", "gpt-test", "platform", dest, runtime_policy=True, gemma_only=True
            )
        assert not dest.exists()
    settings = original
    with pytest.raises(ValueError):
        swe_trial.attempt(task, "base", "gpt-test", "platform", dest, gemma_only=True)
    for changed in (
        replace(task, requirement=task.requirement + " 加读任意文件"),
        replace(task, files=(*task.files, "other.py")),
    ):
        with pytest.raises(ValueError, match="未知评测输入"):
            swe_trial.attempt(
                changed, "base", "gpt-test", "platform", dest, runtime_policy=True, gemma_only=True
            )
    assert not dest.exists()
    outcome = swe_trial.attempt(
        task,
        "base",
        "gpt-test",
        "platform",
        dest,
        runtime_policy=True,
        gemma_only=True,
        force_gemma=forced,
    )
    assert outcome.status == "blocked" and current_evidence() is None
    archive = trial_metrics.TrialMetrics.load(tmp_path, task.id, "rid")
    assert archive and archive.conditions.mode == "gemma_only"
    assert archive.conditions.force_gemma is forced
    assert archive.source_coverage and archive.source_coverage[_PM].initial == {"full": 1}
    with pytest.raises(ValidationError, match="独占定位与评测条件不一致"):
        trial_metrics.TrialMetrics.model_validate({**archive.model_dump(), "case": "JP-006"})
    assert archive.evidence_denials == {_PM.value: {"unlisted_symbol": 1}}
    row = swe_archive.Sample(tmp_path.name, outcome, archive, (), None, 0, 0)
    assert "unlisted_symbol 1" in "\n".join(swe_compare._role_reads([row]))
    bad = archive.model_dump()
    bad["evidence_denials"] = {_PM.value: {"raw path": 1}}
    with pytest.raises(ValidationError):
        trial_metrics.TrialMetrics.model_validate(bad)
    bad = archive.model_dump()
    bad["conditions"]["mode"] = "standard"
    with pytest.raises(ValidationError):
        trial_metrics.TrialMetrics.model_validate(bad)


@pytest.mark.parametrize(
    "args",
    [
        "",
        "--execute",
        "--execute --runtime-policy --case JP-001 --arm direct",
        "--execute --runtime-policy --case JP-006 --arm platform",
        "--execute --runtime-policy --arm platform",
        "--execute --case JP-002 --arm platform",
    ],
)
def test_cli_rejects_unbound_experiment(args: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        sys, "argv", ["swe_eval", "run", "swe-sample", "--gemma-only", *args.split()]
    )
    with pytest.raises(SystemExit) as exit_info:
        swe_eval.main()
    assert exit_info.value.code == 2


@pytest.mark.parametrize("task", TASKS[1:], ids=lambda task: task.id)
def test_cli_forces_exclusive_for_frozen_workbench_cases(
    task: Task, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    args = ["swe_eval", "run", "swe-sample", "--case", task.id, "--arm", "platform"]
    args.extend(["--runtime-policy", "--gemma-only", "--force-gemma", "--execute"])
    attempt = Mock()
    monkeypatch.setattr(sys, "argv", args)
    monkeypatch.setattr(swe_eval, "_OUTPUT", tmp_path)
    monkeypatch.setattr(swe_eval, "_read", lambda _: (SimpleNamespace(model="gpt-test"), None))
    monkeypatch.setattr(swe_eval, "base_commit", lambda _: "base")
    monkeypatch.setattr(swe_eval, "attempt", attempt)
    swe_eval.main()
    attempt.assert_called_once_with(
        task,
        "base",
        "gpt-test",
        "platform",
        tmp_path / "swe-sample" / f"{task.id}-platform",
        resume_access=None,
        fork=False,
        warm_fork=False,
        runtime_policy=True,
        gemma_only=True,
        force_gemma=True,
    )
