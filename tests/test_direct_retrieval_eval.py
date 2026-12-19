"""用虚构的源码和 CLI 回执核实直连检索边界，不启动真实模型。"""

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from backend.config import get_development_settings
from workbench.evaluation import direct_retrieval as direct
from workbench.evaluation import retrieval_eval as evaluation
from workbench.evaluation.swe_trial import _DirectEvents
from workbench.monitor.backend.gemma_reports import read_gemma_reports
from workbench.retrieval import RetrievalResult
from workbench.retrieval.index import SourceIndex

_FILE = "workbench/tools/example.py"
_NAME = _FILE + ":amount"
_SOURCES = {_FILE: "def amount():\r\n    return 42\r\n"}
_CASE = evaluation.Case(
    id="B99", question="定位金额计算", reason="private-reason", expected=[_NAME]
)
_MODEL = "gpt-6.3-astra"


@pytest.mark.parametrize("duplicate", [False, True])
def test_direct_uses_only_the_current_question_and_disposable_read_only_sources(
    monkeypatch: pytest.MonkeyPatch,
    duplicate: bool,
) -> None:
    roots: list[Path] = []
    monkeypatch.setenv("CODEX_THREAD_ID", "parent")

    def invoke(
        args: list[str],
        *,
        cwd: Path,
        events: _DirectEvents,
        prompt: bytes,
        env: dict[str, str],
        **kwargs: object,
    ) -> None:
        roots.append(cwd)
        assert cwd != Path.cwd() and args[args.index("--cd") + 1] == str(cwd)
        assert args[args.index("--sandbox") + 1] == "read-only"
        assert args[args.index("--model") + 1] == _MODEL
        assert 'model_reasoning_effort="low"' in args and "--ephemeral" in args
        assert "CODEX_THREAD_ID" not in env and env["JOBPILOT_CODEX_CHILD"] == "1"
        assert not kwargs.get("standard_tools")
        assert {
            p.relative_to(cwd).as_posix(): p.read_bytes() for p in cwd.rglob("*") if p.is_file()
        } == {_FILE: _SOURCES[_FILE].encode()}
        assert _CASE.question in prompt.decode()
        assert all(s not in prompt.decode() for s in (_NAME, _CASE.reason, _CASE.id))
        schema = json.loads(Path(args[args.index("--output-schema") + 1]).read_bytes())
        assert schema["properties"]["definitions"]["maxItems"] == 3
        events.handle_line(b'{"type":"thread.started"}')
        events.handle_line(
            b'{"type":"turn.completed","usage":{"input_tokens":12,"output_tokens":7,"cached_input_tokens":5}}'
        )
        Path(args[args.index("--output-last-message") + 1]).write_text(
            '{"definitions":["wrong"],"definitions":[],"caller":"","test":""}'
            if duplicate
            else json.dumps(dict(definitions=[_NAME], caller="", test="")),
            encoding="utf8",
        )

    with (
        patch.object(direct, "resolve_codex_cli", return_value="mock"),
        patch.object(direct, "run_metered", side_effect=invoke),
    ):
        symbols = SourceIndex(_SOURCES).symbols
        if duplicate:
            with pytest.raises(ValueError, match="重复字段"):
                direct.retrieve_direct(_CASE.question, _SOURCES, symbols, _MODEL)
        else:
            for _ in range(2):
                result, invalid = direct.retrieve_direct(_CASE.question, _SOURCES, symbols, _MODEL)
                assert not invalid and result.matches[0].name == _NAME
                assert result.model_tokens == 19 and result.model_usage_reports == 1
    assert len(set(roots)) == len(roots) == (1 if duplicate else 2)
    assert all(not root.exists() for root in roots)


@pytest.mark.parametrize("path", ["../outside.py", "tests/hidden.py", "workbench/swe_eval.py"])
def test_outside_sources_are_rejected_before_call(path: str, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="范围"):
        direct._copy_sources(tmp_path, {path: "untrusted"})


@pytest.mark.parametrize(
    ("expected", "predicted", "hits", "exact", "invalid"),
    [
        ([], [], 0, 1, 0),
        ([], ["private-wrong"], 0, 0, 1),
        ([_NAME], [_NAME, "private-wrong"], 1, 0, 1),
        ([_NAME], [_NAME, _NAME], 1, 0, 1),
        ([_NAME], [_NAME], 1, 1, 0),
        ([_NAME], [], 0, 0, 0),
    ],
)
def test_direct_scoring_never_discards_wrong_selections(
    tmp_path: Path, expected: list[str], predicted: list[str], hits: int, exact: int, invalid: int
) -> None:
    symbols = SourceIndex(_SOURCES).symbols
    case = _CASE.model_copy(update={"expected": expected, "id": "B99" if expected else "N99"})
    reply = direct.resolve_answer(
        direct.Answer(definitions=predicted, caller="", test=""), symbols, 2.354, None
    )
    progress = tmp_path / "completed.jsonl"
    with (
        patch.object(direct, "retrieve_direct", return_value=reply) as invoke,
        patch.object(evaluation, "CodeRetriever", side_effect=AssertionError),
    ):
        report = evaluation.evaluate(
            [case], _SOURCES, symbols, use_gemma=False, direct_model=_MODEL, progress=progress
        )
    invoke.assert_called_once_with(case.question, _SOURCES, symbols, _MODEL)
    row = json.loads(progress.read_bytes())
    summary = json.loads(json.dumps(report))["summary"]["all"]
    assert summary["hits"] == hits and summary["exact"] == exact
    assert summary["selected"] == len(predicted) and row["invalid"] == invalid
    assert summary["correct_empty"] == int(not expected and not predicted)
    assert summary["unknown_usage"] == 1 and summary["model_calls"] == 1
    assert "private" not in json.dumps(report)


def test_unconfirmed_call_stops_without_retry_or_empty_credit(tmp_path: Path) -> None:
    progress = tmp_path / "completed.jsonl"
    with (
        patch.object(direct, "resolve_codex_cli", return_value="mock"),
        patch.object(direct, "run_metered") as invoke,
        pytest.raises(RuntimeError, match="未确认"),
    ):
        evaluation.evaluate(
            [_CASE, _CASE],
            _SOURCES,
            SourceIndex(_SOURCES).symbols,
            use_gemma=False,
            direct_model=_MODEL,
            progress=progress,
        )
    assert invoke.call_count == 1 and not progress.exists()


def test_disabled_or_invalid_inputs_cannot_start_a_call() -> None:
    for payload in ({}, {"definitions": [_NAME] * 4}, {"definitions": None}):
        with pytest.raises(ValidationError):
            direct.Answer.model_validate({**payload, "caller": "", "test": ""})
    disabled = get_development_settings().model_copy(update={"enabled": False})
    with (
        patch.object(direct, "get_development_settings", return_value=disabled),
        patch.object(direct, "run_metered") as invoke,
        pytest.raises(RuntimeError, match="未启用"),
    ):
        direct.retrieve_direct(_CASE.question, _SOURCES, {}, _MODEL)
    invoke.assert_not_called()


@pytest.mark.parametrize("interrupted", [False, True])
def test_three_way_run_publishes_only_complete_shared_snapshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupted: bool
) -> None:
    bank = tmp_path / "bank.json"
    bank.write_text(json.dumps([_CASE.model_dump()]), encoding="utf8")
    monkeypatch.setattr(evaluation, "_BANK", bank)
    monkeypatch.setattr(evaluation, "_ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["retrieval_eval", "--gemma", "--codex"])
    reports = tmp_path / "output/tests"
    symbols = SourceIndex(_SOURCES).symbols
    reply = direct.resolve_answer(
        direct.Answer(definitions=[_NAME], caller="", test=""), symbols, 1.5, 20
    )

    def answer(*args: object) -> object:
        assert args[1] is _SOURCES
        assert not read_gemma_reports(reports).retrieval
        if interrupted:
            raise RuntimeError("interrupted")
        return reply

    with (
        patch.object(evaluation, "configured_codex_model", return_value=_MODEL),
        patch.object(evaluation, "load_sources", return_value=_SOURCES) as load,
        patch.object(evaluation, "get_assist_llm") as settings,
        patch.object(
            evaluation, "subprocess", SimpleNamespace(check_output=lambda *a, **k: b"a" * 40)
        ),
        patch.object(evaluation, "CodeRetriever") as retriever,
        patch.object(direct, "retrieve_direct", side_effect=answer) as invoke,
    ):
        settings.return_value.require_ollama.return_value = "gemma4:12b"
        retriever.return_value.retrieve.side_effect = [
            RetrievalResult("found", reply[0].matches, (), (), 1, 0, 0, None),
            reply[0],
        ]
        if interrupted:
            with pytest.raises(RuntimeError, match="interrupted"):
                evaluation.main()
        else:
            evaluation.main()
    load.assert_called_once_with(tmp_path, include_frontend=False)
    assert len(retriever.call_args_list) == 2
    assert all(call.args[0] is _SOURCES for call in retriever.call_args_list)
    assert [call.args[0].use_gemma for call in retriever.return_value.retrieve.call_args_list] == [
        False,
        True,
    ]
    assert invoke.call_count == 1
    archive = read_gemma_reports(reports)
    assert not archive.skipped
    if interrupted:
        assert not archive.retrieval
        assert len(list(reports.glob("pending-retrieval-*/baseline.json"))) == 1
    else:
        assert len(archive.retrieval) == 1
        run = archive.retrieval[0]
        assert run.codex and run.codex.model == _MODEL and run.codex.effort == "low"
        assert run.codex.precision == run.gemma.precision == run.static.precision == 1


def test_codex_requires_explicit_pair_and_a_displayable_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with (
        patch.object(evaluation, "configured_codex_model", return_value="private-alias"),
        patch.object(evaluation, "evaluate") as evaluate,
    ):
        for flags in (["--codex"], ["--codex", "--gemma"]):
            monkeypatch.setattr(sys, "argv", ["retrieval_eval", *flags])
            with pytest.raises(SystemExit):
                evaluation.main()
        evaluate.assert_not_called()
