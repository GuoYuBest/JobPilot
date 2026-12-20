"""专项逐层判分的离线回归。模型只看到虚构题面和授权卡片。"""

import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from workbench.evaluation import evidence_eval as ev
from workbench.evaluation.evidence_report import EvidenceReport, EvidenceRow, case_ids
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
    for pool, status in (([], "pool_empty"), (_POOLS[1:], "not_recalled")):
        with patch.object(ev, "rank_file_candidates", return_value=pool):
            row = ev.evaluate_case(_CASE, _INDEX, _SOURCES)
            assert row.outcome == status and row.calls == 0
    invoke.assert_not_called()
    with patch.object(ev, "rank_file_candidates", return_value=_POOLS):
        missing = _CASE.model_copy(update={"related": _EMPTY})
        row = ev.evaluate_case(missing, _INDEX, _SOURCES)
        assert row.outcome == "related_absent" and row.calls == 1
        invoke.assert_called_once()
        invoke.return_value = "[1,2]"
        assert ev.evaluate_case(_CASE, _INDEX, _SOURCES).outcome == "wrong_primary"
        invoke.return_value = "[0]"
        row = ev.evaluate_case(_CASE, _INDEX, _SOURCES)
        assert (row.stage, row.outcome, row.calls) == ("primary", "model_error", 1)
        assert invoke.call_count == 3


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
        rank.assert_not_called()
        model.assert_called_once()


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
            return EvidenceRow(
                id=case.id,
                role=case.role,
                stage="handoff" if case.id.startswith("E") else "excerpt",
                outcome="passed",
                calls=1 if case.id.startswith("E") else 2,
                known_tokens=0,
                usage_reports=0,
                elapsed_ms=0,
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
        assert EvidenceReport.model_validate_json(report.read_bytes()).split == "diagnostic"
        assert _CALLER not in report.read_text(encoding="utf8")
