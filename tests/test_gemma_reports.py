"""离线面板只汇总完整、可信格式的本地轮次。"""

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from workbench.evaluation.evidence_report import EvidenceRow, case_ids
from workbench.evaluation.retrieval_eval import snapshot_digest
from workbench.monitor.backend import gemma_reports
from workbench.monitor.backend.gemma_reports import p95, read_gemma_reports


def _write(root: Path, index: int, data: object, *, delivery: bool = False) -> Path:
    prefix = "search-delivery" if delivery else "retrieval"
    folder = root / f"{prefix}-{index:032x}"
    folder.mkdir()
    path = folder / ("metrics.json" if delivery else "report.json")
    path.write_text(json.dumps(data), encoding="utf-8")
    modified = 1700000000 + index
    os.utime(path, (modified, modified))
    return path


def _group(calls: int, *, empty: bool = False) -> dict[str, Any]:
    counts = dict(
        cases=1,
        required=0 if empty else 2,
        hits=int(not empty),
        selected=int(not empty),
        exact=int(empty),
        model_calls=calls,
        model_failures=calls // 2,
        unknown_usage=calls // 2,
        known_tokens=0 if not calls else 300,
    )
    return {
        "summary": {
            "all": {
                **counts,
                "mean_ms": 47,
                "precision": None if empty else 1,
                "recall": None if empty else 0.5,
            }
        },
        "rows": [
            {
                "id": "A1",
                "status": "not_found" if empty else "partial",
                "matches": [] if empty else [["private_symbol", 1, "definition"]],
                "elapsed_ms": 47,
                "counts": counts,
            }
        ],
    }


def _report() -> dict[str, Any]:
    return {
        "model": "gemma4:12b",
        "head": "2" * 40,
        "bank_sha256": "3" * 64,
        "dirty": False,
        "project_snapshot": "private/project",
        "gemma": _group(2),
        "static": _group(0),
    }


def _direct_report() -> dict[str, Any]:
    data = _report()
    data["sources"] = {"workbench/private.py": "4" * 64}
    direct = _group(1)
    direct.update(
        model="gpt-5.4",
        effort="low",
        snapshot=snapshot_digest(data["bank_sha256"], data["sources"]),
    )
    direct["rows"][0].update(invalid=0, status="found")
    data["codex"] = direct
    return data


_PRIMARY = ["workbench/private.py:First.lookup", 4, "definition"]
_OTHER = ["workbench/private.py:Second.lookup", 9, "alternative"]
_THIRD = ["workbench/other.py:lookup", 1, "alternative"]


def _ambiguous_group() -> dict[str, Any]:
    group = _group(1)
    group["rows"][0].update(
        status="ambiguous", missing=["caller", "unique_definition"], matches=[_PRIMARY, _OTHER]
    )
    return group


def _sample() -> dict[str, Any]:
    return {
        "tool": "search_code",
        "task": "private text",
        "files": ["private.py", "b.py"],
        "target": "private.py",
        "kept": ["b.py"],
        "filtered": True,
        "before": [4000, 1000],
        "after": [1999, 500],
        "reread": [4000, 1000],
        "extra_ms": 120,
        "gemma_tokens": [420],
    }


def test_evidence_split_and_recorded_time_order(tmp_path: Path) -> None:
    regular = case_ids("diagnostic")
    reserved = case_ids("holdout")
    assert (len(regular), len(reserved)) == (40, 20)
    assert not set(regular).intersection(reserved)
    assert reserved == [
        f"{letter}{number:02d}"
        for letter, start, stop in [
            ("A", 6, 9),
            ("B", 9, 13),
            ("C", 9, 13),
            ("D", 9, 13),
            ("E", 7, 9),
            ("F", 6, 9),
        ]
        for number in range(start, stop)
    ]
    _write(tmp_path, 1, _report())
    for index in range(1, 8):
        folder = tmp_path / f"evidence-{index:032x}"
        folder.mkdir()
        rows = [
            dict(
                id=key,
                role="review",
                stage="handoff" if key.startswith("E") else "rank",
                outcome="wrong_handoff" if key.startswith("E") else "pool_empty",
                calls=int(key.startswith("E")),
                known_tokens=0,
                usage_reports=0,
                elapsed_ms=0,
            )
            for key in reserved
        ]
        data: dict[str, Any] = dict(
            id=folder.name,
            timestamp=f"2026-01-01T00:00:0{9 - index}Z",
            model="gemma4:12b",
            head="a" * 40,
            dirty=False,
            bank_sha256="b" * 64,
            snapshot="c" * 64,
            split="holdout",
            rows=rows,
        )
        if index == 3:
            rows[-1]["id"] = rows[0]["id"]
        elif index == 4:
            data["model"] = "gemma:private"
        elif index == 5:
            data["timestamp"] = "2026-02-30T12:00:00Z"
        elif index == 6:
            data["split"] = "diagnostic"
        elif index == 7:
            rows[0]["id"] = regular[0]
        path = folder / "report.json"
        path.write_text(json.dumps(data), encoding="utf8")
        os.utime(path, (1700000000 + index, 1700000000 + index))
    result = read_gemma_reports(tmp_path)
    assert result.skipped == 5 and len(result.retrieval) == 1
    assert [r.id for r in result.evidence] == [f"evidence-{i:032x}" for i in (1, 2)]
    assert "private" not in result.model_dump_json()


@pytest.mark.parametrize(
    "change",
    [
        dict(stage="handoff", calls=1),
        dict(id="E01"),
        dict(outcome="model_error"),
        dict(stage="primary", outcome="wrong_primary"),
        dict(stage="rank", outcome="pool_empty"),
        dict(stage="role", outcome="related_absent"),
        dict(stage="role", outcome="wrong_related", id="D01"),
        dict(calls=1),
        dict(calls=True),
        dict(usage_reports=0, known_tokens=1),
        dict(usage_reports=3),
        dict(known_tokens=2**53),
        dict(elapsed_ms=float("inf")),
        dict(role="unknown"),
        dict(raw="private"),
    ],
)
def test_evidence_rejects_cross_stage_and_usage_errors(change: dict[str, object]) -> None:
    row = dict(
        id="B01",
        role="planning",
        stage="excerpt",
        outcome="passed",
        calls=2,
        known_tokens=0,
        usage_reports=1,
        elapsed_ms=5.5,
    )
    with pytest.raises(ValidationError):
        EvidenceRow.model_validate({**row, **change})


def test_retrieval_comparison_and_empty_denominators(tmp_path: Path) -> None:
    first = _write(tmp_path, 1, _report())
    empty = _report()
    del empty["dirty"]
    empty.update(static=_group(0, empty=True), gemma=_group(0, empty=True))
    second = _write(tmp_path, 2, empty)
    _write(tmp_path, 3, {"static": _group(0)})
    reports = read_gemma_reports(tmp_path)
    assert not (reports.skipped or reports.limited or reports.unavailable)
    assert "private" not in reports.model_dump_json()
    latest, older = reports.retrieval
    assert latest.model_dump()["codex"] is older.model_dump()["codex"] is None
    assert [latest.id, older.id] == [second.parent.name, first.parent.name]
    assert older.timestamp == datetime.fromtimestamp(1700000001, UTC).isoformat()
    assert older.model == "gemma4:12b" and older.dirty is False and latest.dirty is None
    assert latest.static.precision is latest.static.recall is latest.static.f1 is None
    assert latest.gemma.exact == 1
    assert older.static.model_calls == 0
    assert latest.gemma.ranking_cases is None
    assert older.gemma.recall_at_5 is None and older.gemma.mrr is None
    assert older.gemma.model_dump() == {
        "ranking_cases": 1,
        "rerank_recall_at_5": 0.5,
        "cases": 1,
        "required": 2,
        "hits": 1,
        "selected": 1,
        "exact": 0,
        "model_calls": 2,
        "model_failures": 1,
        "unknown_usage": 1,
        "known_tokens": 300,
        "mean_ms": 47,
        "precision": 1,
        "recall": 0.5,
        "f1": 2 / 3,
    }


def test_gemma_alternatives_do_not_inflate_selected_or_hits(tmp_path: Path) -> None:
    data = _report()
    data["gemma"] = _ambiguous_group()
    _write(tmp_path, 1, data)
    data["gemma"]["rows"][0]["matches"].extend(
        [_THIRD, ["workbench/private.py:other", 15, "reference"]]
    )
    _write(tmp_path, 2, data)
    reports = read_gemma_reports(tmp_path)
    assert reports.skipped == 0 and len(reports.retrieval) == 2
    assert "lookup" not in reports.model_dump_json()
    for report in reports.retrieval:
        assert report.gemma.selected == report.gemma.hits == report.gemma.model_calls == 1
        assert report.gemma.exact == 0 and report.gemma.f1 == 2 / 3


@pytest.mark.parametrize(
    ("fields", "counts"),
    [
        ({"status": "found"}, {}),
        ({"missing": ["http_method"]}, {}),
        ({"missing": "unique_definition"}, {}),
        ({"matches": [_PRIMARY, ["workbench/private.py:Second.other", 9, "alternative"]]}, {}),
        ({"matches": [_PRIMARY, ["workbench/private.py:First.lookup", 9, "alternative"]]}, {}),
        ({"matches": [_PRIMARY, _OTHER, _OTHER]}, {}),
        ({"matches": [_PRIMARY, _OTHER, _THIRD, ["workbench/f.py:lookup", 1, "alternative"]]}, {}),
        ({"matches": [_PRIMARY, _OTHER, ["workbench/f.py:lookup", 1, "definition"]]}, {}),
        ({"matches": [_OTHER]}, {}),
        ({"matches": [["malformed", 1, "definition"], ["other", 2, "alternative"]]}, {}),
        ({}, {"model_calls": 2}),
        ({}, {"model_calls": 0, "known_tokens": 0}),
        ({}, {"model_failures": 1}),
        ({}, {"failed": 1}),
        ({}, {"selected": 2}),
    ],
)
def test_inconsistent_gemma_alternatives_skip_the_round(
    tmp_path: Path, fields: dict[str, Any], counts: dict[str, int]
) -> None:
    group = _ambiguous_group()
    group["rows"][0].update(fields)
    group["rows"][0]["counts"].update(counts)
    group["summary"]["all"].update(counts)
    _write(tmp_path, 1, {**_report(), "gemma": group})
    assert read_gemma_reports(tmp_path).skipped == 1


@pytest.mark.parametrize("group", ["static", "codex"])
def test_alternative_relation_is_forbidden_outside_gemma(tmp_path: Path, group: str) -> None:
    data = _direct_report()
    row = data[group]["rows"][0]
    row.update(matches=[_PRIMARY, _OTHER], missing=["unique_definition"])
    _write(tmp_path, 1, data)
    row["status"] = "ambiguous"
    _write(tmp_path, 2, data)
    assert read_gemma_reports(tmp_path).skipped == 2


def test_codex_binding_invalid_choices_and_missing_usage(tmp_path: Path) -> None:
    data = _direct_report()
    _write(tmp_path, 1, data)
    direct = data["codex"]
    row = direct["rows"][0]
    row.update(invalid=1, status="partial")
    row["counts"].update(selected=2, known_tokens=0, unknown_usage=1)
    direct["summary"]["all"].update(row["counts"], precision=0.5)
    _write(tmp_path, 2, data)
    reports = read_gemma_reports(tmp_path)
    assert reports.skipped == 0
    assert all(
        value not in reports.model_dump_json() for value in ("private", "sources", "snapshot")
    )
    invalid, valid = (r.codex for r in reports.retrieval)
    assert valid and invalid
    assert valid.model == "gpt-5.4" and valid.effort == "low"
    assert valid.model_calls == 1 and valid.known_tokens == 300 and valid.f1 == 2 / 3
    assert invalid.selected == 2 and invalid.exact == 0 and invalid.hits == 1
    assert invalid.f1 == 0.5 and invalid.unknown_usage == 1 and invalid.known_tokens == 0


def test_invalid_codex_choice_is_not_a_correct_empty_answer(tmp_path: Path) -> None:
    data = _direct_report()
    for key, calls in (("static", 0), ("gemma", 2), ("codex", 1)):
        data[key].update(_group(calls, empty=True))
    direct = data["codex"]
    row = direct["rows"][0]
    row.update(invalid=1, status="partial")
    row["counts"].update(selected=1, exact=0)
    direct["summary"]["all"].update(row["counts"], precision=0)
    _write(tmp_path, 1, data)
    row["counts"]["exact"] = direct["summary"]["all"]["exact"] = 1
    _write(tmp_path, 2, data)
    reports = read_gemma_reports(tmp_path)
    assert reports.skipped == 1
    score = reports.retrieval[0].codex
    assert score and score.exact == 0 and score.f1 == 0 and score.recall is None


def test_invalid_codex_reports_never_fall_back_to_two_groups(tmp_path: Path) -> None:
    _write(tmp_path, 1, _report())
    data = _direct_report()
    direct = data["codex"]
    invalid: list[dict[str, Any]] = [
        {"codex": None},
        {"bank_sha256": "f" * 64},
        {"sources": {"workbench/private.py": "f" * 64}},
        {"codex": {**direct, "effort": "high"}},
        {"codex": {**direct, "model": "gpt-5.4-private"}},
        {"codex": {**direct, "rows": []}},
        {"codex": {**direct, "rows": direct["rows"] * 2}},
        {"codex": {**direct, "summary": {}}},
    ]
    for index, changes in enumerate(invalid, start=2):
        _write(tmp_path, index, {**data, **changes})
    for index, sources in enumerate(
        ({"../private.py": "4" * 64}, {"workbench/private.py": "g" * 64}, {}), start=10
    ):
        direct["snapshot"] = snapshot_digest(data["bank_sha256"], sources)
        _write(tmp_path, index, {**data, "sources": sources})
    reports = read_gemma_reports(tmp_path)
    assert reports.skipped == 11
    assert len(reports.retrieval) == 1 and reports.retrieval[0].codex is None


@pytest.mark.parametrize("group", ["static", "gemma", "codex"])
def test_only_direct_rows_must_have_invalid_count(tmp_path: Path, group: str) -> None:
    data = _direct_report()
    row = data[group]["rows"][0]
    if group == "codex":
        del row["invalid"]
    else:
        row["invalid"] = 0
    _write(tmp_path, 1, data)
    assert read_gemma_reports(tmp_path).skipped == 1


@pytest.mark.parametrize(
    ("fields", "counts"),
    [
        ({"id": "B1"}, {}),
        ({"status": "failed"}, {}),
        ({"status": "partial", "invalid": 1}, {}),
        ({"invalid": False}, {}),
        ({}, {"model_calls": 2}),
        ({}, {"model_failures": 1}),
        ({}, {"failed": 1}),
        ({}, {"model_calls": 0, "known_tokens": 0}),
        ({}, {"unknown_usage": 1}),
    ],
)
def test_direct_rows_require_one_successful_call_and_matching_case(
    tmp_path: Path, fields: dict[str, Any], counts: dict[str, int]
) -> None:
    data = _direct_report()
    direct = data["codex"]
    direct["rows"][0].update(fields)
    direct["rows"][0]["counts"].update(counts)
    direct["summary"]["all"].update(counts)
    _write(tmp_path, 1, data)
    assert read_gemma_reports(tmp_path).skipped == 1


def test_direct_row_missing_from_longer_comparison_is_not_complete(tmp_path: Path) -> None:
    data = _direct_report()
    for key in ("static", "gemma"):
        group = data[key]
        row = group["rows"][0]
        group["rows"].append({**row, "id": "A2"})
        group["summary"]["all"].update({k: 2 * v for k, v in row["counts"].items()})
    _write(tmp_path, 1, data)
    assert read_gemma_reports(tmp_path).skipped == 1


def test_delivery_counts_targets_usage_and_only_filtered_rereads(tmp_path: Path) -> None:
    kept = _sample()
    kept.update(
        kept=kept["files"],
        choices=[],
        filtered=False,
        after=kept["before"],
        extra_ms=180,
        gemma_tokens=[],
    )
    path = _write(tmp_path, 1, [_sample(), kept], delivery=True)
    reports = read_gemma_reports(tmp_path)
    assert "private" not in reports.model_dump_json()
    assert reports.skipped == 0
    assert reports.delivery[0].model_dump() == {
        "id": path.parent.name,
        "timestamp": datetime.fromtimestamp(1700000001, UTC).isoformat(),
        "cases": 2,
        "filtered": 1,
        "retained": 1,
        "usage_reports": 1,
        "before_tokens": 2000,
        "after_tokens": 1500,
        "reread_tokens": 1000,
        "known_tokens": 420,
        "mean_ms": 150,
        "p95_ms": 180,
    }
    assert p95([]) is None
    assert p95([float(i) for i in range(20, 0, -1)]) == 19


def test_reject_inconsistent_retrieval_and_unsafe_labels(tmp_path: Path) -> None:
    _write(tmp_path, 1, _report())
    invalid: list[dict[str, Any]] = [
        {"model": "gemma:private"},
        {"head": "private"},
        {"dirty": 1},
        {"bank_sha256": "g" * 64},
        {"static": _group(1)},
        {"gemma": _group(0, empty=True)},
    ]
    for index, fields in enumerate(invalid, start=2):
        _write(tmp_path, index, {**_report(), **fields})
    data = _report()
    row = data["gemma"]["rows"][0]
    invalid_rows: list[dict[str, Any]] = [
        {"id": "B2"},
        {"status": "failed"},
        {"matches": []},
        {"elapsed_ms": 999},
        {"counts": {**row["counts"], "cases": True}},
    ]
    for index, changes in enumerate(invalid_rows, start=20):
        data["gemma"]["rows"] = [{**row, **changes}]
        _write(tmp_path, index, data)
    data["gemma"]["rows"] = [row, row]
    _write(tmp_path, 30, data)
    data["gemma"]["rows"] = [row]
    data["gemma"]["summary"]["all"]["precision"] = 0.2
    _write(tmp_path, 31, data)
    reports = read_gemma_reports(tmp_path)
    assert len(reports.retrieval) == 1 and reports.skipped == 13
    assert "private" not in reports.model_dump_json()


@pytest.mark.parametrize(
    "changes",
    [
        {"after": [1999, 503]},
        {"before": [4001, 1001]},
        {"after": [4000, 1000]},
        {"filtered": False},
        {"filtered": 1},
        {"extra_ms": float("nan")},
        {"gemma_tokens": [-1]},
        {"gemma_tokens": [3, 4]},
        {"target": "other.py"},
        {"kept": ["other.py"]},
        {"choices": ["private.py"]},
        {"choices": None},
    ],
)
def test_reject_whole_delivery_on_inconsistent_sample(
    tmp_path: Path, changes: dict[str, Any]
) -> None:
    _write(tmp_path, 1, [_sample(), {**_sample(), **changes}], delivery=True)
    reports = read_gemma_reports(tmp_path)
    assert not reports.delivery and reports.skipped == 1


def test_unsafe_and_corrupt_rounds_are_isolated(tmp_path: Path) -> None:
    assert read_gemma_reports(tmp_path / "missing").unavailable
    (tmp_path / "retrieval-private").mkdir()
    assert not read_gemma_reports(tmp_path).unavailable
    _write(tmp_path, 1, _report())
    (tmp_path / "private").hardlink_to(_write(tmp_path, 2, _report()))
    _write(tmp_path, 3, {}).write_bytes(b"x" * (1024**2 + 1))
    _write(tmp_path, 4, {}).write_bytes(b'{"static":1,"static":2}')
    _write(tmp_path, 5, {}).write_bytes(b"\xff")
    (tmp_path / f"retrieval-{6:032x}").mkdir()
    reports = read_gemma_reports(tmp_path)
    assert len(reports.retrieval) == 1 and reports.skipped == 5
    assert "private" not in reports.model_dump_json()


def test_limit_rounds_and_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gemma_reports, "_MAX_REPORTS", 1)
    _write(tmp_path, 1, _report())
    latest = _write(tmp_path, 2, _report())
    reports = read_gemma_reports(tmp_path)
    assert reports.limited and [r.id for r in reports.retrieval] == [latest.parent.name]
    monkeypatch.setattr(gemma_reports, "_MAX_ENTRIES", 1)
    reports = read_gemma_reports(tmp_path)
    assert reports.limited and len(reports.retrieval) == 1


def test_rankings_distinguish_final_order_empty_and_cutoff(tmp_path: Path) -> None:
    data = _direct_report()
    for group in ("static", "gemma", "codex"):
        row = data[group]["rows"][0]
        row["matches"] = [
            ["unrelated", 2, "definition"],
            ["helper", 1, "caller"],
            ["answer", 3, "definition"],
            ["other", 4, "definition"],
        ]
        row.update(hit_ranks=[2], missing=["truncated"])
        row["counts"].update(selected=3)
        data[group]["summary"]["all"].update(selected=3, precision=1 / 3)
    data["static"]["rows"][0]["initial_ranks"] = [2, 5]
    _write(tmp_path, 1, data)
    run = read_gemma_reports(tmp_path).retrieval[0]
    assert run.static.recall_at_5 == run.gemma.recall_at_5 == 1
    assert run.gemma.rerank_recall_at_5 == 0.5
    assert run.static.rerank_recall_at_5 is None and not run.gemma.initial_replayed
    assert run.codex and run.codex.mrr == run.gemma.mrr == run.static.mrr == 0.5
    assert run.codex.recall_at_5 is run.codex.rerank_recall_at_5 is None
    assert "answer" not in run.model_dump_json()


@pytest.mark.parametrize("bad", [[True], [0], [6], [1, 1], [2], [1, 5]])
def test_invalid_rank_never_changes_score(tmp_path: Path, bad: list[int]) -> None:
    data = _report()
    data["static"]["rows"][0].update(hit_ranks=[1], initial_ranks=bad)
    _write(tmp_path, 1, data)
    assert read_gemma_reports(tmp_path).skipped == 1


def test_old_rankings_require_matching_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _direct_report()
    name = "workbench/private.py:answer"
    answers = {"A1": [name, "workbench/private.py:another"]}
    for group in ("static", "gemma", "codex"):
        data[group]["rows"][0]["matches"][0][0] = name
    _write(tmp_path, 1, data)
    digest = data["codex"]["snapshot"]
    supplement = tmp_path / f"initial-{digest}.json"
    supplement.write_text(json.dumps({"snapshot": digest, "initial": {"A1": [name]}}))
    missing = read_gemma_reports(tmp_path).retrieval[0]
    assert missing.gemma.mrr is missing.gemma.recall_at_5 is None
    monkeypatch.setattr(
        gemma_reports, "historical_ranking_banks", lambda: {data["bank_sha256"]: answers}
    )
    score = read_gemma_reports(tmp_path).retrieval[0].gemma
    assert score.mrr == 1 and score.initial_replayed and score.recall_at_5 == 0.5
    for snapshot, initial in [(digest, ["wrong"]), ("2" * 64, [name]), (digest, [name, name])]:
        supplement.write_text(json.dumps({"snapshot": snapshot, "initial": {"A1": initial}}))
        score = read_gemma_reports(tmp_path).retrieval[0].gemma
        assert score.mrr == 1 and score.recall_at_5 is None and not score.initial_replayed
