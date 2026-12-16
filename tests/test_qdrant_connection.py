import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest
from qdrant_client import QdrantClient

from backend.config import Settings, load_settings
from backend.database import QdrantStore, open_store


@pytest.mark.parametrize(
    ("values", "missing"),
    [
        ({}, "qdrant.path"),
        ({"qdrant": {"path": "unused"}}, "qdrant.collection"),
        ({"qdrant": {"path": "unused", "collection": "jobs"}}, "embedding.dimension"),
    ],
)
def test_incomplete_settings_never_open_a_client(values: dict[str, object], missing: str) -> None:
    settings = Settings.model_validate(values)
    with patch("backend.database.qdrant_connection.QdrantClient") as client:
        with pytest.raises(ValueError, match=missing), open_store(settings):
            pytest.fail("不应打开未配置的数据库")
        client.assert_not_called()


def test_local_store_uses_settings_and_releases_directory(tmp_path: Path) -> None:
    source = tmp_path / "settings.json"
    values = {
        "qdrant": {"path": "vectors", "collection": "test_jobs"},
        "embedding": {"dimension": 2},
        "retrieval": {"top_k": 1},
    }
    source.write_text(json.dumps(values), encoding="utf-8")
    with open_store(load_settings(source)) as store:
        store.add(1, [1.0, 0.0])
        store.add(2, [0.0, 1.0])
        assert [hit.id for hit in store.search([1.0, 0.0])] == [1]
        assert len(store.search([1.0, 0.0], limit=2)) == 2

    del values["retrieval"]
    source.write_text(json.dumps(values), encoding="utf-8")
    with open_store(load_settings(source)) as reopened:
        assert reopened.get(1) is not None
        with pytest.raises(ValueError, match="retrieval.top_k"):
            reopened.search([1.0, 0.0])
        assert len(reopened.search([1.0, 0.0], limit=2)) == 2


def test_remote_settings_use_explicit_url_and_key_without_network() -> None:
    url = "https://vectors.example.org:6333/"
    settings = Settings.model_validate(
        {"qdrant": {"url": url, "collection": "jobs"}, "embedding": {"dimension": 2}}
    )
    client = QdrantClient(":memory:")
    with patch("backend.database.qdrant_connection.QdrantClient", return_value=client) as factory:
        with open_store(settings, api_key="test-only") as store:
            with open_store(settings, api_key="test-only") as nested:
                assert nested is store
            with pytest.raises(RuntimeError, match="凭据"), open_store(settings, api_key="other"):
                pytest.fail("不同凭据不应共享连接")
            assert store.get(1) is None
        factory.assert_called_once_with(url=url, api_key="test-only")


def test_nested_store_releases_only_after_last_exit(tmp_path: Path) -> None:
    values = {"qdrant": {"path": tmp_path, "collection": "jobs"}, "embedding": {"dimension": 2}}
    settings = Settings.model_validate(values)
    other = Settings.model_validate({**values, "llm": {"model": "unrelated"}})
    with open_store(settings) as outer:
        with pytest.raises(ArithmeticError), open_store(other, api_key="unused") as nested:
            assert nested is outer
            raise ArithmeticError
        outer.add(1, [1.0, 0.0])
    with open_store(settings) as reopened:
        assert reopened is not outer
        assert reopened.get(1) is not None


def test_cross_thread_store_reuse_does_not_hold_lock_during_yield(tmp_path: Path) -> None:
    settings = Settings.model_validate(
        {"qdrant": {"path": tmp_path, "collection": "jobs"}, "embedding": {"dimension": 2}}
    )

    def borrow() -> QdrantStore:
        with open_store(settings) as nested:
            return nested

    with ThreadPoolExecutor(max_workers=1) as pool, open_store(settings) as outer:
        assert pool.submit(borrow).result(timeout=5) is outer
        assert outer.get(1) is None


def test_active_store_rejects_incompatible_settings(tmp_path: Path) -> None:
    db = {"path": tmp_path, "collection": "jobs"}
    values = {"qdrant": db, "embedding": {"dimension": 2}}
    with open_store(Settings.model_validate(values)) as store:
        for change in (
            {"qdrant": {**db, "path": tmp_path / "other"}},
            {"qdrant": {**db, "collection": "other"}},
            {"embedding": {"dimension": 3}},
            {"retrieval": {"top_k": 1}},
        ):
            conflict = Settings.model_validate({**values, **change})
            with pytest.raises(RuntimeError, match="活动连接"), open_store(conflict):
                pytest.fail("不同配置不应共享连接")
        assert store.get(1) is None
    assert not (tmp_path / "other").exists()


def test_initialization_failure_releases_client_and_allows_retry(tmp_path: Path) -> None:
    settings = Settings.model_validate(
        {"qdrant": {"path": tmp_path, "collection": "jobs"}, "embedding": {"dimension": 2}}
    )
    with patch("backend.database.qdrant_connection.QdrantStore", side_effect=TimeoutError):
        with pytest.raises(TimeoutError), open_store(settings):
            pytest.fail("初始化失败时不能返回未就绪实例")
    with open_store(settings) as store:
        assert store.get(1) is None
