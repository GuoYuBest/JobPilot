"""专项逐层判分的离线回归。模型只看到虚构题面和授权卡片。"""

import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from workbench.evaluation import evidence_eval as ev
from workbench.evaluation.evidence_report import (
    EvidenceRanking,
    EvidenceReport,
    EvidenceRow,
    case_ids,
)
from workbench.models import query_features
from workbench.retrieval.index import SourceIndex

_PATH = "workbench/tools/invoice.py"
_INVOICE = f"{_PATH}:Invoice"
_CALLER = f"{_PATH}:save"
_EMPTY = f"{_PATH}:empty"
_SOURCES = {
    _PATH: (
        "class Invoice:\n"
        "    amount: int\n"
        "def save():\n"
        "    return Invoice()\n"
        "def empty():\n"
        "    return None\n"
    )
}
_INDEX = SourceIndex(_SOURCES)
_CASE = ev.EvidenceCase(
    id="B01",
    task=f"在 {_PATH} 定位 Invoice 和负责构造的调用方。",
    primary=_INVOICE,
    related=_CALLER,
    role="development",
    anchor="return Invoice()",
)
_POOLS = [_INDEX.symbols[_INVOICE], _INDEX.symbols[_EMPTY]]


def test_case_marks_real_numbered_source_only() -> None:
    ev._check_case(_CASE, _INDEX)
    assert ev._delivered(_CASE, [_INVOICE, _CALLER], _INDEX, _SOURCES)
    header = f"代码2 {_CALLER} L3-4"
    for text in (
        f"{header}\n… 省略 L4-4\n代码3 other L4-5\n4:     return Invoice()",
        f"{header}\n静态声明 L4 return Invoice()",
        f"{header}\n3:     return Invoice()",
        f"{header}\n4:     return Invoice() + 1",
        f"代码1 other L3-4\n4:     return Invoice()\n{header}",
        "",
    ):
        with patch.object(ev, "render_role_evidence", return_value=text):
            assert not ev._delivered(_CASE, [_INVOICE, _CALLER], _INDEX, _SOURCES)


@pytest.mark.parametrize(
    "change",
    [
        {"related": _INVOICE},
        {"task": _PATH + " " + _PATH},
        {"anchor": "not present"},
        {"related": "untracked.py:save"},
        {"task": f"在 {_PATH} 定位 empty"},
        {"id": "E01", "related": None, "anchor": None, "handoff": [_INVOICE] * 3},
    ],
)
def test_invalid_reference_rejected_before_model(change: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        ev._check_case(_CASE.model_copy(update=change), _INDEX)


def test_separate_candidate_gap_and_selection_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    invoke = Mock(return_value="[1]")
    monkeypatch.setattr(query_features, "_invoke_gemma", invoke)
    other = [_INDEX.symbols[_EMPTY], _INDEX.symbols[_CALLER]]
    for pool, status in (([], "pool_empty"), (other, "not_recalled")):
        with patch.object(ev, "rank_file_candidates", return_value=pool):
            row = ev.evaluate_case(_CASE, _INDEX, _SOURCES)
            assert row.outcome == status and row.calls == 0
            assert row.ranking == EvidenceRanking(
                pool_size=len(pool), initial_rank=0, selected=0, hit_rank=0
            )
    invoke.assert_not_called()
    with patch.object(ev, "rank_file_candidates", return_value=_POOLS):
        missing = _CASE.model_copy(update={"related": _EMPTY})
        row = ev.evaluate_case(missing, _INDEX, _SOURCES)
        assert row.outcome == "related_absent" and row.calls == 1
        assert row.ranking == EvidenceRanking(pool_size=2, initial_rank=1, selected=1, hit_rank=1)
        invoke.assert_called_once()
        invoke.return_value = "[1,2]"
        assert ev.evaluate_case(_CASE, _INDEX, _SOURCES).outcome == "wrong_primary"
        invoke.return_value = "[0]"
        row = ev.evaluate_case(_CASE, _INDEX, _SOURCES)
        assert (row.stage, row.outcome, row.calls) == ("primary", "model_error", 1)
        assert row.ranking == EvidenceRanking(pool_size=2, initial_rank=1, selected=0, hit_rank=0)
        assert invoke.call_count == 3


@pytest.mark.parametrize(
    ("answer", "selected", "hit_rank"),
    [("[3,6,1]", 3, 2), ("[6,2]", 2, 1), ("[1]", 1, 0), ("[]", 0, 0)],
)
def test_primary_ranks_keep_original_order(answer: str, selected: int, hit_rank: int) -> None:
    sources = {_PATH: _SOURCES[_PATH] + "".join(f"def item{i}(): pass\n" for i in range(3))}
    index = SourceIndex(sources)
    pool = [s for s in index.local_python.values() if s.name != _INVOICE]
    pool.append(index.symbols[_INVOICE])
    with (
        patch.object(ev, "rank_file_candidates", return_value=pool) as rank,
        patch.object(query_features, "_invoke_gemma", return_value=answer) as model,
    ):
        row = ev.evaluate_case(_CASE, index, sources)
    rank.assert_called_once()
    model.assert_called_once()
    assert row.outcome == "wrong_primary"
    assert row.ranking == EvidenceRanking(
        pool_size=6, initial_rank=6, selected=selected, hit_rank=hit_rank
    )
    assert _INVOICE not in row.model_dump_json() and answer not in row.model_dump_json()


@pytest.mark.parametrize(
    ("development", "expected"),
    [([2], "passed"), ([], "wrong_related"), ([1], "model_error")],
)
def test_original_ids_role_isolation_and_usage(
    development: list[int], expected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompts = []

    def invoke(prompt: object, text: str, schema: object, record: Callable[[int], None]) -> str:
        prompts.append(json.loads(text))
        record(23)
        if prompt is query_features._DEFINITION_PROMPT:
            return "[1]"
        return json.dumps(dict(review=[2], development=development, planning=[], testing=[]))

    monkeypatch.setattr(query_features, "_invoke_gemma", invoke)
    with patch.object(ev, "rank_file_candidates", return_value=_POOLS):
        row = ev.evaluate_case(_CASE, _INDEX, _SOURCES)
    assert row.outcome == expected
    assert row.ranking == EvidenceRanking(pool_size=2, initial_rank=1, selected=1, hit_rank=1)
    assert (row.calls, row.usage_reports, row.known_tokens) == (2, 2, 46)
    assert len(prompts) == 2 and all(p["task"] == _CASE.task for p in prompts)
    assert all(s not in json.dumps(prompts) for s in ("B01", "return Invoice()", "anchor"))


def test_no_supplement_and_incomplete_excerpts(monkeypatch: pytest.MonkeyPatch) -> None:
    invoke = Mock(return_value="[2]")
    monkeypatch.setattr(query_features, "_invoke_gemma", invoke)
    case = _CASE.model_copy(
        update={"primary": _EMPTY, "id": "D03", "related": None, "anchor": "return None"}
    )
    with patch.object(ev, "rank_file_candidates", return_value=_POOLS):
        row = ev.evaluate_case(case, _INDEX, _SOURCES)
        assert (row.outcome, row.calls, row.usage_reports) == ("passed", 1, 0)
        assert row.ranking == EvidenceRanking(pool_size=2, initial_rank=2, selected=1, hit_rank=1)
        invoke.assert_called_once()
        with patch.object(ev, "render_role_evidence", return_value="… 省略 L6-6"):
            assert ev.evaluate_case(case, _INDEX, _SOURCES).outcome == "excerpt_missing"


@pytest.mark.parametrize(
    ("answer", "status"),
    [
        ("[2]", "passed"),
        ("[2,3]", "wrong_handoff"),
        ("[]", "wrong_handoff"),
        ("[99]", "model_error"),
    ],
)
def test_handoff_does_not_use_ranking(answer: str, status: str) -> None:
    case = _CASE.model_copy(
        update={
            "id": "E01",
            "related": None,
            "anchor": None,
            "handoff": [_EMPTY, _INVOICE, _CALLER],
        }
    )
    ev._check_case(case, _INDEX)
    with (
        patch.object(query_features, "_invoke_gemma", return_value=answer) as model,
        patch.object(ev, "rank_file_candidates") as rank,
    ):
        row = ev.evaluate_case(case, _INDEX, _SOURCES)
        assert row.outcome == status and row.calls == 1
        assert "ranking" not in row.model_dump()
        rank.assert_not_called()
        model.assert_called_once()


@pytest.mark.parametrize(
    ("stage", "outcome", "values"),
    [
        ("rank", "pool_empty", (2, 0, 0, 0)),
        ("rank", "not_recalled", (0, 0, 0, 0)),
        ("rank", "not_recalled", (1, 0, 0, 0)),
        ("rank", "not_recalled", (2, 1, 0, 0)),
        ("rank", "not_recalled", (2, 0, 1, 0)),
        ("primary", "model_error", (2, 1, 1, 0)),
        ("primary", "wrong_primary", (2, 1, 1, 1)),
        ("primary", "wrong_primary", (2, 1, 2, 0)),
        ("primary", "wrong_primary", (2, 1, 3, 1)),
        ("primary", "wrong_primary", (2, 0, 1, 0)),
        ("primary", "wrong_primary", (2, 3, 1, 0)),
        ("primary", "wrong_primary", (3, 1, 1, 2)),
        ("primary", "wrong_primary", (8, 1, 4, 1)),
        ("primary", "wrong_primary", (9, 1, 2, 1)),
        ("primary", "wrong_primary", (2, 1, 1, -1)),
        ("primary", "wrong_primary", (2, True, 1, 0)),
        ("role", "model_error", (2, 1, 0, 0)),
        ("excerpt", "passed", (2, 1, 2, 1)),
        ("handoff", "passed", (2, 1, 1, 1)),
    ],
)
def test_invalid_ranking_rejected(stage: str, outcome: str, values: tuple[int, ...]) -> None:
    row = dict(
        id="E01" if stage == "handoff" else "B01",
        role="planning",
        stage=stage,
        outcome=outcome,
        calls={"rank": 0, "role": 2, "excerpt": 2}.get(stage, 1),
        known_tokens=0,
        usage_reports=0,
        elapsed_ms=0,
    )
    EvidenceRow.model_validate(row)
    ranking = dict(zip(("pool_size", "initial_rank", "selected", "hit_rank"), values, strict=True))
    with pytest.raises(ValueError):
        EvidenceRow.model_validate({**row, "ranking": ranking})


def test_bank_isolates_all_labelled_files() -> None:
    sources = {}
    cases = []
    for key in case_ids("diagnostic") + case_ids("holdout"):
        path = f"workbench/tools/invoice_{key.lower()}.py"
        sources[path] = _SOURCES[_PATH]
        invoice, caller, empty = (f"{path}:{name}" for name in ("Invoice", "save", "empty"))
        linked = key[0] in "BC"
        handoff = key[0] == "E"
        cases.append(
            ev.EvidenceCase(
                id=key,
                role="testing",
                task=f"在 {path} 定位 Invoice",
                primary=invoice,
                related=caller if linked else None,
                anchor=None if handoff else ("return Invoice()" if linked else "amount: int"),
                handoff=[invoice, caller, empty] if handoff else [],
            ).model_dump()
        )
    index = SourceIndex(sources)
    raw = json.dumps(cases).encode()
    for split in ("diagnostic", "holdout"):
        assert [c.id for c in ev.validate_bank(raw, index, split)] == case_ids(split)
    cases[5]["related"] = "workbench/tools/invoice_f08.py:save"
    with pytest.raises(ValueError, match="文件重叠"):
        ev.validate_bank(json.dumps(cases).encode(), index, "diagnostic")


def test_freeze_check_and_publication(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "cases.json"
    path.write_bytes(b"[]")
    monkeypatch.setattr(ev, "_BANK", path)
    monkeypatch.setattr(ev, "_ROOT", tmp_path)
    monkeypatch.setattr(ev, "load_sources", Mock(return_value=_SOURCES))
    cases = [_CASE.model_copy(update={"id": key}) for key in case_ids("diagnostic")]
    monkeypatch.setattr(ev, "validate_bank", Mock(return_value=cases))
    monkeypatch.setattr(sys, "argv", ["test"])
    with patch.object(ev, "evaluate_case") as evaluate:
        ev.main()
        evaluate.assert_not_called()
        assert not (tmp_path / "output").exists()
        monkeypatch.setattr(sys, "argv", ["test", "--execute"])

        def answer(case: ev.EvidenceCase, *_: object) -> EvidenceRow:
            is_handoff = case.id.startswith("E")
            ranking = EvidenceRanking(pool_size=2, initial_rank=1, selected=1, hit_rank=1)
            return EvidenceRow(
                id=case.id,
                role=case.role,
                stage="handoff" if is_handoff else "excerpt",
                outcome="passed",
                calls=1 if is_handoff else 2,
                known_tokens=0,
                usage_reports=0,
                elapsed_ms=0,
                **({} if is_handoff else {"ranking": ranking}),
            )

        evaluate.side_effect = answer
        with (
            patch.object(subprocess, "check_output", side_effect=[b"a" * 40, b""]),
            patch.object(ev, "get_assist_llm") as llm,
        ):
            llm.return_value.require_gemma.return_value = "gemma4:12b"
            ev.main()
        assert evaluate.call_count == 40
        (report,) = (tmp_path / "output/tests").glob("evidence-*/report.json")
        archive = EvidenceReport.model_validate_json(report.read_bytes())
        assert archive.split == "diagnostic"
        assert _CALLER not in report.read_text(encoding="utf8")
        data = json.loads(report.read_bytes())
        assert sum("ranking" in row for row in data["rows"]) == 34
        assert archive.model_dump() == data
        first = data["rows"][0]
        for invalid in (None, {"pool_size": 2}, {**first["ranking"], "answer": 1}):
            with pytest.raises(ValueError):
                EvidenceRow.model_validate({**first, "ranking": invalid})
        del data["rows"][0]["ranking"]
        with pytest.raises(ValueError, match="名次记录不完整"):
            EvidenceReport.model_validate(data)
        for row in data["rows"]:
            row.pop("ranking", None)
        assert EvidenceReport.model_validate(data).model_dump() == data
