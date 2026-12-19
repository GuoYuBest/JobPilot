"""离线面板只汇总完整、可信格式的本地轮次。"""

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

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
    assert [latest.id, older.id] == [second.parent.name, first.parent.name]
    assert older.timestamp == datetime.fromtimestamp(1700000001, UTC).isoformat()
    assert older.model == "gemma4:12b" and older.dirty is False and latest.dirty is None
    assert latest.static.precision is latest.static.recall is latest.static.f1 is None
    assert latest.gemma.exact == 1
    assert older.static.model_calls == 0
    assert older.gemma.model_dump() == {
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
