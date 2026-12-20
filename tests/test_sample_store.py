"""只用临时样本库和虚构数据核对采集配置、批次边界和保留策略。"""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from backend.config.settings import (
    DevelopmentSettings,
    GemmaStages,
    load_development_settings,
    load_settings,
)
from workbench.capture import sample_store
from workbench.capture.sample_store import SampleStore, open_samples

_ALIAS = "a" * 32
_OTHER = "b" * 32
_FIRST = "1" * 32
_SECOND = "2" * 32
_DAY = 86_400


@pytest.fixture
def sample_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "capture" / "example.sqlite3"
    monkeypatch.setattr(sample_store, "_get_sample_path", lambda: path)
    return path


def _begin(
    store: SampleStore, alias: str = _ALIAS, run: str = _FIRST, *, resume: bool = False
) -> bool:
    return store.begin(alias, run, resume=resume, retention_days=1, metadata='{"version":1}')


@pytest.mark.parametrize(
    "capture",
    [
        None,
        {},
        {"enabled": False},
        {"stages": GemmaStages.all_disabled().model_dump()},
        *[
            {
                "enabled": True,
                "stages": {**GemmaStages.all_disabled().model_dump(), "c": True},
                "retention_days": days,
            }
            for days in (1, 365)
        ],
    ],
)
def test_capture_defaults_and_overrides_are_independent_of_inference(
    sample_path: Path, monkeypatch: pytest.MonkeyPatch, capture: dict[str, object] | None
) -> None:
    config = sample_path.parent.parent / "settings.json"
    monkeypatch.setattr("backend.config.settings._DEFAULT_FILE", config)
    development: dict[str, object] = {"enabled": True}
    if capture is not None:
        development["capture"] = capture
    config.write_text(json.dumps({"development": development}), encoding="utf-8")
    settings = load_development_settings()
    assert settings == load_settings(config).development
    assert not settings.auto_route
    assert settings.gemma_stages == GemmaStages.all_enabled()
    assert settings.capture.model_dump() == {
        "enabled": True,
        "stages": dict.fromkeys("abcdefghi", True),
        "retention_days": 30,
        **(capture or {}),
    }
    assert not sample_path.parent.exists()


@pytest.mark.parametrize(
    "capture",
    [
        {"enabled": 1},
        {"enabled": "true"},
        {"stages": {"a": True}},
        {"stages": {**GemmaStages.all_disabled().model_dump(), "i": 1}},
        {"path": "other.sqlite3"},
        *[{"retention_days": value} for value in (0, 366, True, 7.0, "5", None)],
    ],
)
def test_invalid_capture_settings_are_rejected(capture: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        DevelopmentSettings.model_validate({"capture": capture})


def test_resume_is_separate_and_cannot_revive_deleted_samples(sample_path: Path) -> None:
    with open_samples() as original:
        assert not _begin(original, resume=True)
        assert _begin(original)
        original.append(_FIRST, '{"stage":"a"}')
        with closing(sqlite3.connect(sample_path)) as reader:
            assert reader.execute("SELECT record FROM records").fetchone() == ('{"stage":"a"}',)
        original.finish(_FIRST, '{"status":"waiting"}')
        with pytest.raises(LookupError):
            original.append(_FIRST, "{}")
    with open_samples() as resumed:
        assert not _begin(resumed, run=_SECOND)
        assert not _begin(resumed, resume=True)
        assert not _begin(resumed, _OTHER, _FIRST)
        assert _begin(resumed, run=_SECOND, resume=True)
        resumed.append(_SECOND, '{"stage":"b"}')
        with closing(sqlite3.connect(sample_path)) as reader:
            assert reader.execute(
                "SELECT run, resume, metadata, outcome FROM runs ORDER BY run"
            ).fetchall() == [
                (_FIRST, 0, '{"version":1}', '{"status":"waiting"}'),
                (_SECOND, 1, '{"version":1}', None),
            ]
        with open_samples() as maintenance:
            assert maintenance.delete(_ALIAS) == 1
            assert maintenance.delete(_ALIAS) == 0
        with pytest.raises(LookupError):
            resumed.append(_SECOND, "{}")
        with pytest.raises(LookupError):
            resumed.finish(_SECOND, "{}")
        assert not _begin(resumed, resume=True)
    with closing(sqlite3.connect(sample_path)) as reader:
        assert not reader.execute("SELECT 1 FROM runs").fetchall()
        assert not reader.execute("SELECT 1 FROM records").fetchall()


def test_prune_uses_latest_activity_and_releases_interrupted_runs(sample_path: Path) -> None:
    with patch.object(sample_store, "time", return_value=0) as clock:
        with open_samples() as store:
            assert _begin(store)
            store.finish(_FIRST, "{}")
            clock.return_value = _DAY - 1
            assert _begin(store, run=_SECOND, resume=True)
            clock.return_value = 2 * _DAY
            with open_samples() as other:
                assert other.prune(1) == 0
                assert _begin(other, _OTHER, "3" * 32)
                other.finish("3" * 32, "{}")
            clock.return_value += 1
            store.append(_SECOND, "{}")
        with open_samples() as store:
            clock.return_value = 3 * _DAY
            assert store.prune(1) == 1
            with closing(sqlite3.connect(sample_path)) as reader:
                assert reader.execute("SELECT run FROM runs ORDER BY run").fetchall() == [
                    (_FIRST,),
                    (_SECOND,),
                ]
            clock.return_value += 1
            assert not _begin(store, resume=True)
            assert store.prune(1) == 0
    with closing(sqlite3.connect(sample_path)) as reader:
        assert not reader.execute("SELECT 1 FROM records").fetchall()


def test_concurrent_sessions_share_connection_and_keep_ownership(sample_path: Path) -> None:
    ready = Barrier(4, timeout=10)

    def write_sample(index: int) -> bool:
        with open_samples() as store:
            ready.wait()
            run = str(index) * 32
            if not _begin(store, _ALIAS if index < 2 else run, run):
                return False
            store.append(run, json.dumps({"index": index}))
            store.finish(run, "{}")
            return True

    with patch.object(sample_store, "_connect", wraps=sample_store._connect) as connect:
        with ThreadPoolExecutor(max_workers=4) as pool:
            assert sum(pool.map(write_sample, range(4))) == 3
        connect.assert_called_once()
    assert sample_store._connection is None
    with closing(sqlite3.connect(sample_path)) as reader:
        rows = reader.execute("SELECT run, record FROM records").fetchall()
        assert len(rows) == 3
        assert all(run == str(json.loads(record)["index"]) * 32 for run, record in rows)


def test_failed_commit_keeps_run_active_and_store_reusable(sample_path: Path) -> None:
    with open_samples() as store, closing(sqlite3.connect(sample_path)) as reader:
        assert _begin(store)
        reader.execute("BEGIN")
        reader.execute("SELECT run FROM runs").fetchall()
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            store.finish(_FIRST, "{}")
        reader.rollback()
        assert reader.execute("SELECT outcome FROM runs").fetchone() == (None,)
        store.append(_FIRST, "{}")
        store.finish(_FIRST, "{}")
        assert reader.execute("SELECT outcome FROM runs").fetchone() == ("{}",)


@pytest.mark.parametrize("suffix", ["", "-wal", "-journal", "-shm"])
def test_reject_linked_sample_files(sample_path: Path, suffix: str) -> None:
    sample_path.parent.mkdir()
    original = sample_path.with_name("original")
    original.write_bytes(b"sample")
    sample_path.with_name(sample_path.name + suffix).hardlink_to(original)
    with pytest.raises(OSError, match="独立文件"), open_samples():
        pytest.fail("不能打开链接目标")
    assert sample_store._connection is None and original.read_bytes() == b"sample"
