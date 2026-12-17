"""真实题集静态核验，模拟本机模型并检查 LangSmith 离线评分。"""

import json
import socket
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
import pytest
from pydantic import ValidationError

from backend.config import get_assist_llm
from backend.llm import LocalLlm
from core.monitor import code_cases, code_eval
from core.monitor.code_cases import BANKS, Bank, Reading, Search, Symbol, lexical_search, load_bank
from core.monitor.code_eval import Choice, Prediction, Selection, _predict, score_batch
from core.monitor.langsmith_eval import local_client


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
    (tmp_path / "core").mkdir()
    (tmp_path / "core/example.py").write_text(
        "class Record:\n    @property\n    def key(self):\n        return 1\n"
        "def duplicate(): pass\ndef duplicate(): pass\n",
        encoding="utf8",
    )
    rows = code_cases._source_index("core/example.py")
    assert set(rows) == {"core/example.py:Record.key", "core/example.py:Record"}
    prop = rows["core/example.py:Record.key"]
    assert (prop.start, prop.end) == (2, 4)
    assert "@property" in prop.code and "duplicate" not in prop.code
    for invalid in ("../core/x.py", "core/../x.py", "core/example.txt", "D:/core/x.py"):
        with pytest.raises(ValueError):
            code_cases._source_index(invalid)
    with pytest.raises(ValueError):
        load_bank("../other")


def test_bank_rejects_unknown_answer_and_duplicate_ids() -> None:
    bank, _ = load_bank("monitor")
    for bad in (
        bank.cases[0].model_copy(update={"expected": ["core/other.py:find"]}),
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
