"""真实题集静态核验，模拟本机模型并检查 LangSmith 离线评分。"""

import json
import re
import socket
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
import pytest
from pydantic import ValidationError

from backend.config import get_assist_llm
from backend.llm import LocalLlm
from workbench.evaluation import code_cases, code_eval
from workbench.evaluation.code_cases import (
    BANKS,
    Bank,
    Reading,
    Search,
    Symbol,
    lexical_search,
    load_bank,
)
from workbench.evaluation.code_eval import Choice, Prediction, Selection, _predict, score_batch
from workbench.evaluation.langsmith_eval import local_client
from workbench.tools.file_snapshot import read_snapshot
from workbench.workflow.intent.work_plan import RequirementDocument


def test_workflow_reading_keeps_legacy_locations_together_on_invalid_path() -> None:
    bank, _ = load_bank("workflow")
    reading = next(item for item in bank.reading if item.id == "WR4")
    location = next(item for item in bank.cases if item.id == "W04")
    assert set(reading.symbols) < set(location.expected)
    lines = re.findall("“([^”]+)”", reading.question)
    assert len(lines) == 4
    text = "\n".join(lines)
    document = RequirementDocument(
        verdict="ready",
        goal="核对定位",
        scope="模拟模块",
        acceptance="保留原始编号",
        questions="",
        reverse="检查遗漏",
        counterexample="路径越界",
        conflict="无冲突",
        feasibility=text,
    )
    assert document.location_hints() == (text, ())
    assert reading.options["ABCD".index(reading.answer)] == "整段原文不变，不提取任何定位"
    valid = document.model_copy(update={"feasibility": text.replace("../b.py", "src/b.py")})
    prose, hints = valid.location_hints()
    assert prose == lines[0] and [hint.line for hint in hints] == [12, 2, 8]


@pytest.mark.parametrize("name", BANKS)
def test_code_dataset_has_resolvable_answers_and_distractors(name: str) -> None:
    bank, symbols = load_bank(name)
    examples = [json.loads(row) for row in code_eval.export_examples(name, bank, symbols)]
    assert len(examples) == len(bank.cases) + len(bank.reading)
    assert all(not (set(row["inputs"]) & {"answer", "reason"}) for row in examples)
    assert examples[0]["inputs"]["catalog"] == [s.card for s in symbols]
    assert set(examples[-1]["inputs"]["sources"]) == set(bank.reading[-1].symbols)
    assert len(bank.cases) == 10 and len(bank.reading) == 4
    assert sum(not q.expected for q in bank.cases) == 1
    assert sum(len({k.split(":")[0] for k in q.expected}) > 1 for q in bank.cases) >= 3
    assert len(set(bank.symbols).difference(*(q.expected for q in bank.cases))) >= 6
    assert all(s.code and s.end >= s.start and s.name in s.card for s in symbols)
    for item in [*bank.cases, *bank.reading]:
        assert isinstance(item, Search | Reading)
        for flip in [True, False]:
            prompt = code_eval._prompt(item, symbols, flip)
            assert item.reason not in prompt and item.question in prompt
            assert len((code_eval._SYSTEM + prompt).encode()) + 768 <= 8192


def test_ast_source_boundary_and_decorators(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(code_cases, "_ROOT", tmp_path)
    (tmp_path / "workbench").mkdir()
    (tmp_path / "workbench/example.py").write_text(
        "class Record:\n    @property\n    def key(self):\n        return 1\n"
        "def duplicate(): pass\ndef duplicate(): pass\n",
        encoding="utf8",
    )
    rows = code_cases._source_index("workbench/example.py")
    assert set(rows) == {"workbench/example.py:Record.key", "workbench/example.py:Record"}
    prop = rows["workbench/example.py:Record.key"]
    assert (prop.start, prop.end) == (2, 4)
    assert "@property" in prop.code and "duplicate" not in prop.code
    for invalid in (
        "../workbench/x.py",
        "workbench/../x.py",
        "workbench/example.txt",
        "D:/workbench/x.py",
    ):
        with pytest.raises(ValueError):
            code_cases._source_index(invalid)
    with pytest.raises(ValueError):
        load_bank("../other")


def test_backend_bank_uses_only_fixed_history() -> None:
    with patch.object(code_cases, "read_snapshot", wraps=read_snapshot) as read:
        bank, _ = load_bank("backend")
    assert {key.partition(":")[0] for key in bank.symbols} == code_cases._BACKEND_PATHS
    assert [call.args[0].name for call in read.call_args_list] == ["code-backend.json"]
    with patch.object(subprocess, "run", side_effect=AssertionError("历史越界")):
        for path in ("backend/config/settings.py", "workbench/example.py", "../backend/x.py"):
            with pytest.raises(ValueError):
                code_cases._source_index(path, is_backend_bank=True)
        load_bank("monitor")
        load_bank("workflow")


def test_backend_bank_rejects_repository_redirect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_DIR", "other")
    with (
        patch.object(subprocess, "run", side_effect=AssertionError("跨仓读取")),
        pytest.raises(ValueError, match="Git 历史"),
    ):
        load_bank("backend")


def test_backend_bank_missing_history_never_reads_worktree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    missing = "0" * 40
    monkeypatch.setattr(code_cases, "_BACKEND_COMMIT", missing)
    with (
        patch.object(code_cases, "read_snapshot", wraps=read_snapshot) as read,
        pytest.raises(ValueError, match=missing),
    ):
        load_bank("backend")
    assert read.call_count == 1


@pytest.mark.parametrize(
    "raw", [pytest.param(b"\xff", id="encoding"), pytest.param(bytes(1024**2 + 1), id="size")]
)
def test_backend_bank_rejects_invalid_blob(raw: bytes) -> None:
    with (
        patch.object(subprocess, "run", return_value=Mock(stdout=raw)) as run,
        pytest.raises(ValueError, match="Git 历史"),
    ):
        load_bank("backend")
    args = run.call_args.args[0]
    assert "--no-lazy-fetch" in args and "--no-replace-objects" in args
    assert args[-1].startswith("5c461c7a2f3ec4bc795d7a5297549d14d0bdfd8f:")


def test_bank_rejects_unknown_answer_and_duplicate_ids() -> None:
    bank, _ = load_bank("monitor")
    for bad in (
        bank.cases[0].model_copy(update={"expected": ["workbench/other.py:find"]}),
        bank.cases[0].model_copy(update={"id": bank.reading[0].id}),
    ):
        with pytest.raises(ValidationError):
            Bank(symbols=bank.symbols, cases=[bad], reading=bank.reading)


def test_reverse_mapping_no_gold_or_out_of_range_lookup() -> None:
    llm = Mock(spec=LocalLlm)
    candidates = [Symbol(key, 1, 1, "pass", key) for key in ("a", "b", "c")]
    search = Search(id="S01", question="检查入口", expected=["b"], reason="隐藏的解释")
    llm.invoke_structured.return_value = Selection(ids=[1, 3])
    assert _predict(llm, search, candidates, True, 8192).selected == ["c", "a"]
    assert llm.invoke_structured.call_args.kwargs["verify_model"] is True
    assert "隐藏的解释" not in llm.invoke_structured.call_args.args[0]
    for ids in ([0], [4], [1, 1]):
        llm.invoke_structured.return_value = Selection(ids=ids)
        assert _predict(llm, search, candidates, False, 8192).invalid
    q = Reading(
        id="R01",
        question="输出什么",
        reason="不可见",
        symbols=["a"],
        options=list("甲乙丙丁"),
        answer="D",
    )
    llm.invoke_structured.return_value = Choice(choice="B")
    assert _predict(llm, q, candidates, True, 8192).selected == ["C"]
    assert "A. 丁" in llm.invoke_structured.call_args.args[0]
    with pytest.raises(ValueError):
        _predict(llm, q, candidates, False, 10)
    assert llm.invoke_structured.call_count == 5
    assert lexical_search("", candidates, cards=True) == []


def test_code_scoring_offline_and_invalid_is_not_correct_abstention() -> None:
    items: list[Search | Reading] = [
        Search(id="R01", question="找实现", expected=["a", "b"], reason="实现"),
        Search(id="R02", question="超出范围", expected=[], reason="无匹配"),
        Search(id="R03", question="核查接口", expected=["a"], reason="接口"),
    ]
    answers = {
        "R01": Prediction(["b", "a"], 0),
        "R02": Prediction([], 0, invalid=True),
        "R03": Prediction(["b"], 0),
    }
    with (
        patch.object(socket.socket, "connect", side_effect=AssertionError("TCP")) as tcp,
        local_client() as client,
    ):
        results = score_batch(client, "example", items, answers)
        assert [r["exact"] for r in results] == [True, False, False]
        assert results[2]["missing"] == ["a"] and results[2]["extra"] == ["b"]
        with pytest.raises(ValueError):
            score_batch(client, "example", items, {})
        tcp.assert_not_called()


@pytest.mark.parametrize("status", [{}, {"cloud": {"disabled": False}}])
def test_local_model_requires_cloud_disabled(status: dict[str, object]) -> None:
    with patch.object(httpx.Client, "get") as get:
        get.return_value.raise_for_status.return_value.json.return_value = status
        with pytest.raises(RuntimeError):
            code_eval._local_digest(get_assist_llm("retrieval"))
        get.assert_called_once_with("/api/status")


def test_static_counts_include_extra_and_empty_results() -> None:
    cases = [
        Search(id="S01", question="接口", expected=["a"], reason="接口"),
        Search(id="S02", question="调用", expected=["a", "b"], reason="调用"),
        Search(id="S03", question="超出范围", expected=[], reason="无匹配"),
    ]
    symbols = [Symbol(name, 1, 1, name * 2, name) for name in "ab"]
    predictions = {q.id: Prediction([], 0) for q in cases}
    counts = code_eval._search_counts(cases, predictions, symbols)
    assert code_eval._summary(counts)["precision"] is None
    predictions["S01"] = Prediction(["a", "b"], 1)
    predictions["S02"] = Prediction(["b"], 1)
    counts = code_eval._search_counts(cases, predictions, symbols)
    assert code_eval._summary(counts) == {
        "cases": 3,
        "hits": 2,
        "required": 3,
        "selected": 3,
        "selected_chars": 6,
        "positives": 2,
        "complete": 1,
        "correct_empty": 1,
        "exact": 1,
        "recall": 2 / 3,
        "precision": 2 / 3,
    }


def test_static_cli_scores_search_only_without_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(code_eval, "_OUTPUT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["code_eval", "--static-only"])
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    with (
        patch.object(code_eval, "_model_run", side_effect=AssertionError("模型")) as model,
        patch.object(code_eval, "_predict", side_effect=AssertionError("推理")) as predict,
        patch.object(socket.socket, "connect", side_effect=AssertionError("TCP")) as tcp,
        patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS")) as dns,
    ):
        code_eval.main()
        for call in (model, predict, tcp, dns):
            call.assert_not_called()
    (folder,) = tmp_path.iterdir()
    report = json.loads((folder / "report.json").read_text(encoding="utf8"))
    examples = (folder / "dataset.jsonl").read_text(encoding="utf8").splitlines()
    assert len(examples) == 30 and all(
        json.loads(s)["metadata"]["task"] == "search" for s in examples
    )
    assert report["mode"] == "static" and report["model"] is None
    assert report["skipped_reading"] == 12
    assert set(report["banks"]) == set(BANKS)
    assert set(report["summary"]) == {"source", "ast", "static"}
    for key, total in report["summary"].items():
        assert total["cases"] == 30 and total["positives"] == 27
        assert total["selected_chars"] == sum(
            row["summary"][key]["selected_chars"] for row in report["banks"].values()
        )
        for row in report["banks"].values():
            assert row["skipped_reading"] == 4 and set(row["results"]) == set(report["summary"])
            scored = row["results"][key]
            assert [r["id"] for r in scored] == [q["id"] for q in row["bank"]["cases"]]
            assert all(len(r["selected"]) <= 3 for r in scored)
            assert sum(r["exact"] for r in scored) == row["summary"][key]["exact"]


def test_static_cli_rejects_invalid_selection_without_publishing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(code_eval, "_OUTPUT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["code_eval", "--static-only"])
    with (
        patch.object(code_eval, "lexical_search", return_value=[0]),
        pytest.raises(ValueError, match="越界"),
    ):
        code_eval.main()
    with (
        patch(
            "workbench.retrieval.code_search.rank_symbols",
            return_value=[Symbol("other", 1, 1, "", "")],
        ),
        pytest.raises(ValueError, match="未知的位置"),
    ):
        code_eval.main()
    assert not list(tmp_path.iterdir())
    monkeypatch.setattr(sys, "argv", ["code_eval", "--static-only", "--port", "1234"])
    with pytest.raises(SystemExit) as error:
        code_eval.main()
    assert error.value.code == 2
