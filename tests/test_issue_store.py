"""隔离评测复盘库的读写、证据合并及冲突回归。"""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from workbench.evaluation import issue_store as store
from workbench.evaluation.issue_records import Finding, IssueCase, Observation, Timeline

_RID = "7" * 32
_EVENT = Observation(event="material.reread", timestamp=datetime(2026, 1, 1, tzinfo=UTC))
_TIMELINE = Timeline(events=(_EVENT, _EVENT))


@pytest.fixture(autouse=True)
def database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "issues" / "issues.sqlite3"
    monkeypatch.setattr(store, "issue_path", lambda: path)
    return path


def _case(**changes: Any) -> IssueCase:
    fields = dict(
        request_id=_RID,
        round_id="swe-test",
        case="JP-002",
        revision=2,
        build="a" * 16,
        mode="standard",
        force_gemma=False,
        task_status="completed",
        stop_reason=None,
        result="pending",
        fixed=None,
        retained=None,
        patch_sha256="b" * 64,
        timeline=_TIMELINE,
    )
    return IssueCase.model_validate(fields | changes)


def test_empty_store_is_read_only(database: Path) -> None:
    assert not store.list_cases()
    with pytest.raises(ValueError):
        store.decide(_RID, "keep")
    assert not database.parent.exists()


def test_clean_grade_only_fills_missing_evidence(database: Path) -> None:
    clean = _case(timeline=Timeline(), result="resolved", fixed=3, retained=2)
    assert not store.save_case(clean, existing_only=True)
    assert not database.parent.exists()
    assert store.save_case(_case(timeline=Timeline(gaps=("missing_log",))))
    store.decide(_RID, "keep")
    other = clean.model_copy(update={"request_id": "3" * 32, "round_id": "swe-other"})
    assert not store.save_case(other, existing_only=True)
    assert store.save_case(clean, existing_only=True)
    assert not store.save_case(clean, existing_only=True)
    assert store.list_cases() == [(clean, "keep")]


def test_clean_grade_cannot_erase_known_signal() -> None:
    previous = _case(timeline=Timeline(events=(_EVENT,), gaps=("missing_start",)))
    assert store.save_case(previous)
    with pytest.raises(ValueError):
        store.save_case(_case(timeline=Timeline(), result="resolved"), existing_only=True)
    assert store.list_cases() == [(previous, "pending")]


def test_concurrent_insert_and_screening(database: Path) -> None:
    record = _case()
    with ThreadPoolExecutor(4) as pool:
        assert sum(pool.map(store.save_case, [record] * 8)) == 1
    assert store.list_cases() == [(record, "pending")]
    store.decide(_RID, "keep")
    before = database.stat().st_mtime_ns
    assert not store.save_case(record)
    assert database.stat().st_mtime_ns == before
    assert store.list_cases() == [(record, "keep")]
    with pytest.raises(ValueError):
        store.decide("f" * 32, "dismiss")
    store.decide(_RID, "dismiss")
    assert store.list_cases() == [(record, "dismiss")]
    # 操作已结束，Windows 上也能重命名，连接未泄漏。
    database.rename(database.with_name("closed.sqlite3"))


def test_grade_preserves_repeated_events_and_decision_across_log_rotation() -> None:
    partial = Timeline(events=(_EVENT,), gaps=("missing_start",))
    assert store.save_case(_case(timeline=partial))
    store.decide(_RID, "keep")
    assert store.save_case(_case())
    graded = _case(result="resolved", fixed=3, retained=2)
    assert store.save_case(graded.model_copy(update={"timeline": partial}))
    assert not store.save_case(_case())
    assert not store.save_case(graded)
    assert store.list_cases() == [(graded, "keep")]


def test_continuation_preserves_previous_observations() -> None:
    blocked = _case(result="blocked", patch_sha256=None, task_status="blocked")
    assert store.save_case(blocked)
    store.decide(_RID, "dismiss")
    with pytest.raises(ValueError):
        store.save_case(_case(mode="resume"))
    resumed = _case(
        mode="resume",
        revision=5,
        timeline=Timeline(
            events=(*_TIMELINE.events, _EVENT),
            findings=(Finding(source="review", message="模拟审查发现"),),
        ),
    )
    assert store.save_case(resumed)
    assert not store.save_case(resumed)
    assert store.list_cases() == [(resumed, "dismiss")]


@pytest.mark.parametrize(
    "changes",
    [
        {"request_id": "6" * 32},
        {"case": "JP-003"},
        {"round_id": "swe-other"},
        {"patch_sha256": "d" * 64},
        {"result": "unresolved"},
        {"fixed": 1},
        {"timeline": Timeline()},
        {
            "timeline": Timeline(
                events=(_EVENT.model_copy(update={"role": "other"}),), gaps=("lost",)
            )
        },
    ],
)
def test_conflicting_evidence_does_not_change_record(changes: dict[str, Any]) -> None:
    original = _case(result="resolved", fixed=3, retained=2)
    assert store.save_case(original)
    with pytest.raises(ValueError):
        store.save_case(original.model_copy(update=changes))
    assert store.list_cases() == [(original, "pending")]


@pytest.mark.parametrize("suffix", ["", "-journal", "-shm", "-wal"])
def test_reject_linked_database_and_sidecars(database: Path, suffix: str) -> None:
    other = database.parent.parent / "sample.sqlite3"
    other.write_bytes(b"isolated")
    database.parent.mkdir()
    database.with_name(database.name + suffix).hardlink_to(other)
    with pytest.raises(OSError):
        store.save_case(_case())
    with pytest.raises(OSError):
        store.list_cases()
    assert other.read_bytes() == b"isolated"


def test_corrupt_snapshot_is_not_replaced(database: Path) -> None:
    assert store.save_case(_case())
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("UPDATE issues SET request_id=?", ("2" * 32,))
    with pytest.raises(ValueError):
        store.list_cases()
    with pytest.raises(ValueError):
        store.save_case(_case())
