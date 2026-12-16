from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from traceback import format_exception
from unittest.mock import DEFAULT, patch
from uuid import uuid4

import pytest
from langchain_core.documents import Document
from langchain_core.embeddings import DeterministicFakeEmbedding
from qdrant_client import QdrantClient, models

from backend.config import Settings
from backend.database import PointAlreadyExistsError, QdrantStore, open_store


@pytest.fixture
def store() -> Iterator[QdrantStore]:
    with closing(QdrantClient(":memory:")) as client:
        yield QdrantStore(client, "jobs", 2)


def test_add_replace_and_delete(store: QdrantStore) -> None:
    point_id = str(uuid4())
    store.add(point_id, [1.0, 0.0], {"title": "FDE", "draft": True})
    with pytest.raises(PointAlreadyExistsError):
        store.add(point_id, [0.0, 1.0])
    original = store.get(point_id)
    assert original is not None
    assert original.payload == {"title": "FDE", "draft": True}
    assert original.vector == [1.0, 0.0]

    store.update(point_id, [0.0, 1.0], {"title": "Architect"})
    updated = store.get(point_id)
    assert updated is not None
    assert updated.vector == [0.0, 1.0]
    assert updated.payload == {"title": "Architect"}

    store.delete(point_id)
    store.delete(point_id)
    with pytest.raises(KeyError):
        store.update(point_id, [1.0, 0.0], {})
    assert store.get(point_id) is None
    assert store.search([0.0, 1.0]) == []


def test_cosine_search_and_filtered_pagination(store: QdrantStore) -> None:
    store.add(1, [3.0, 4.0], {"city": "深圳"})
    store.add(2, [1.0, 0.0], {"city": "上海"})
    store.add(3, [0.0, 1.0], {"city": "深圳"})
    query_filter = models.Filter(
        must=[models.FieldCondition(key="city", match=models.MatchValue(value="深圳"))]
    )

    hits = store.search([1.0, 0.0], limit=2)
    assert [hit.id for hit in hits] == [2, 1]
    assert hits[1].score == pytest.approx(0.6)
    filtered = store.search([1.0, 0.0], query_filter=query_filter, score_threshold=0.5)
    assert [hit.id for hit in filtered] == [1]

    first, cursor = store.scroll(limit=1, query_filter=query_filter)
    assert [point.id for point in first] == [1]
    assert cursor is not None
    last, end = store.scroll(limit=1, offset=cursor, query_filter=query_filter)
    assert [point.id for point in last] == [3]
    assert end is None


@pytest.mark.parametrize("vector", [[1.0], [0.0, 0.0], [float("nan"), 1.0], [1.0, float("inf")]])
def test_invalid_vectors_are_rejected(store: QdrantStore, vector: list[float]) -> None:
    with pytest.raises(ValueError):
        store.add(1, vector)
    with pytest.raises(ValueError):
        store.search(vector)
    assert store.get(1) is None


@pytest.mark.parametrize("point_id", [-1, 2**64, "invalid-id", True])
def test_invalid_ids_are_rejected(store: QdrantStore, point_id: str | int) -> None:
    with pytest.raises(ValueError):
        store.add(point_id, [1.0, 0.0])


@pytest.mark.parametrize("limit", [0, -1, True, 1.0, "1"])
def test_limits_require_positive_integers(store: QdrantStore, limit: int) -> None:
    with pytest.raises(ValueError, match="limit 必须是正整数"):
        store.search([1.0, 0.0], limit=limit)
    with pytest.raises(ValueError, match="limit 必须是正整数"):
        store.scroll(limit=limit)


def test_boolean_size_cannot_create_collection() -> None:
    with closing(QdrantClient(":memory:")) as client:
        with pytest.raises(ValueError, match="vector_size 必须是正整数"):
            QdrantStore(client, "jobs", True)
        assert not client.collection_exists("jobs")


def test_collection_persists_across_reopen_and_size_mismatch(tmp_path: Path) -> None:
    path = str(tmp_path / "qdrant")
    with closing(QdrantClient(path=path)) as client:
        QdrantStore(client, "jobs", 2).add(1, [1.0, 0.0], {"version": 1})

    with closing(QdrantClient(path=path)) as client:
        with pytest.raises(ValueError):
            QdrantStore(client, "jobs", 3)
        point = QdrantStore(client, "jobs", 2).get(1)
        assert point is not None
        assert point.payload == {"version": 1}


def test_incompatible_distance_is_not_reconfigured() -> None:
    with closing(QdrantClient(":memory:")) as client:
        config = models.VectorParams(size=2, distance=models.Distance.DOT)
        client.create_collection("jobs", vectors_config=config)
        with pytest.raises(ValueError):
            QdrantStore(client, "jobs", 2)
        assert client.get_collection("jobs").config.params.vectors == config


def test_invalid_uuid_cannot_delete_an_existing_point(store: QdrantStore) -> None:
    key = str(uuid4())
    store.add(key, [1.0, 0.0])
    with pytest.raises(ValueError):
        store.delete(key.replace("-", "---"))
    assert store.get(key) is not None


@pytest.mark.parametrize("scale", [1e60, 1e-100])
def test_vector_scale_cannot_corrupt_cosine_distance(store: QdrantStore, scale: float) -> None:
    store.add(1, [scale, 0.0])
    point = store.get(1)
    assert point is not None and point.vector == [1.0, 0.0]
    assert store.search([scale, 0.0])[0].score == pytest.approx(1)


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        {"private-field": float("nan")},
        {"private-field": [{"cost": float("inf")}]},
        {"private-field": (1, 2)},
        {"private-field": b"private-value"},
        {"private-field": {1: "private-value"}},
    ],
)
def test_bad_payload_cannot_erase_previous_data(
    store: QdrantStore, invalid: dict[str, object]
) -> None:
    original: dict[str, object] = {
        "title": "FDE",
        "details": [None, True, 42, 0.5, {"city": "深圳"}],
    }
    store.add(1, [1.0, 0.0], original)
    with pytest.raises(ValueError, match="JSON") as caught:
        store.update(1, [0.0, 1.0], invalid)
    trace = "".join(format_exception(caught.value))
    assert "private-field" not in trace and "private-value" not in trace
    point = store.get(1)
    assert point is not None and point.payload == original and point.vector == [1.0, 0.0]


def test_outdated_service_rejected_before_creating_collection() -> None:
    with closing(QdrantClient(":memory:")) as client:
        old = models.VersionInfo(title="qdrant", version="1.16.0")
        with patch.object(client, "info", return_value=old), pytest.raises(RuntimeError):
            QdrantStore(client, "jobs", 2)
        assert not client.collection_exists("jobs")


def test_incomplete_service_version_cannot_bypass_write_guard() -> None:
    with closing(QdrantClient(":memory:")) as client:
        incomplete = models.VersionInfo(title="qdrant", version="2")
        with patch.object(client, "info", return_value=incomplete), pytest.raises(ValueError):
            QdrantStore(client, "jobs", 2)
        assert not client.collection_exists("jobs")


def test_minimum_supported_service_version_allows_writes() -> None:
    with closing(QdrantClient(":memory:")) as client:
        minimum = models.VersionInfo(title="qdrant", version="1.17.0")
        with patch.object(client, "info", return_value=minimum):
            db = QdrantStore(client, "jobs", 2)
        db.add(1, [1.0, 0.0])
        assert db.get(1) is not None


def test_unconfirmed_write_is_not_reported_as_success() -> None:
    with closing(QdrantClient(":memory:")) as client:
        db = QdrantStore(client, "jobs", 2)
        pending = models.UpdateResult(status=models.UpdateStatus.WAIT_TIMEOUT)
        with patch.object(client, "upsert", return_value=pending), pytest.raises(RuntimeError):
            db.add(1, [1.0, 0.0])
        with patch.object(client, "delete", return_value=pending), pytest.raises(RuntimeError):
            db.delete(1)


def test_concurrent_insert_does_not_overwrite_or_claim_the_other_value() -> None:
    with closing(QdrantClient(":memory:")) as client:
        db = QdrantStore(client, "jobs", 2)
        db.add(1, [0.0, 1.0])
        # 预读未命中，但另一写入方在写入前抢先占用了 ID。
        with patch.object(client, "retrieve", wraps=client.retrieve, side_effect=[[], DEFAULT]):
            with pytest.raises(RuntimeError):
                db.add(1, [1.0, 0.0])
        saved = db.get(1)
        assert saved is not None and saved.vector == [0.0, 1.0]


def test_langchain_document_round_trip(store: QdrantStore) -> None:
    embeddings = DeterministicFakeEmbedding(size=2)
    documents = store.as_langchain(embeddings)
    key = str(uuid4())
    doc = Document(page_content="深圳测试岗位", metadata={"city": "深圳"})
    documents.add_documents([doc], ids=[key])
    point = store.get(key)
    assert point is not None
    assert point.payload == {"page_content": doc.page_content, "metadata": doc.metadata}
    hit = store.search(embeddings.embed_query(doc.page_content), limit=1)[0]
    assert hit.id == key and hit.score == pytest.approx(1)
    match = documents.similarity_search(doc.page_content, k=1)[0]
    assert match.page_content == doc.page_content
    assert match.metadata["city"] == "深圳"
    store.delete(key)
    assert documents.similarity_search(doc.page_content) == []


def test_multivector_mode_survives_reopen_and_rejects_incompatible_collections(
    tmp_path: Path,
) -> None:
    db = {"path": tmp_path, "collection": "jobs"}
    with pytest.raises(ValueError):
        Settings.model_validate({"qdrant": {**db, "is_multivector": 1}})
    config = {"embedding": {"dimension": 2}, "retrieval": {"top_k": 2}}
    single = Settings.model_validate({**config, "qdrant": db})
    multi = Settings.model_validate({**config, "qdrant": {**db, "is_multivector": True}})
    with open_store(multi) as store:
        with pytest.raises(RuntimeError, match="活动连接"), open_store(single):
            pytest.fail("不得以不同模式复用集合")
        store.add_vectors(1, [[5, 0], [0, 3]])
        store.add(2, [3, 4])
        with pytest.raises(ValueError, match="多向量"):
            store.as_langchain(DeterministicFakeEmbedding(size=2))
    with pytest.raises(ValueError, match="is_multivector"), open_store(single):
        pytest.fail("不得用单向量模式打开多向量集合")
    with open_store(multi) as reopened:
        saved = reopened.get(1)
        assert saved and saved.vector == [[1, 0], [0, 1]]
        assert [p.id for p in reopened.search([0, 1])] == [1, 2]
        assert [p.id for p in reopened.search([1, 0], score_threshold=0.9)] == [1]


def test_multivector_insert_validates_whole_batch_and_has_one_winner() -> None:
    with closing(QdrantClient(":memory:")) as client:
        single = QdrantStore(client, "legacy", 2)
        rows = [[1.0, 0.0], [0.0, 1.0]]
        with pytest.raises(ValueError):
            single.add_vectors(1, rows)
        with pytest.raises(ValueError):
            QdrantStore(client, "legacy", 2, is_multivector=True)
        assert single.get(1) is None
        store = QdrantStore(client, "chunks", 2, is_multivector=True)
        for invalid in ([], [rows[0], [1.0]], [rows[0], [float("nan"), 1.0]]):
            with pytest.raises(ValueError):
                store.add_vectors(1, invalid)
        assert store.get(1) is None

        def insert(_: int) -> bool:
            try:
                store.add_vectors(1, rows)
            except PointAlreadyExistsError:
                return False
            return True

        with (
            patch.object(client, "upsert", wraps=client.upsert) as write,
            ThreadPoolExecutor(max_workers=4) as pool,
        ):
            assert sum(pool.map(insert, range(4))) == 1
            write.assert_called_once()
        saved = store.get(1)
        assert saved and saved.vector == rows


def test_multivector_readback_checks_all_rows_in_order() -> None:
    with closing(QdrantClient(":memory:")) as client:
        store = QdrantStore(client, "chunks", 2, is_multivector=True)
        rows = [[1.0, 0.0], [0.0, 1.0]]
        for key, readback in enumerate((rows[:1], rows[::-1], [rows[0], rows[0]])):
            wrong = models.Record(id=key, payload={}, vector=readback)
            with (
                patch.object(client, "retrieve", side_effect=[[], [wrong]]),
                patch.object(client, "upsert", wraps=client.upsert) as write,
                pytest.raises(RuntimeError, match="核对不一致"),
            ):
                store.add_vectors(key, rows)
            write.assert_called_once()
            saved = store.get(key)
            assert saved and saved.vector == rows
