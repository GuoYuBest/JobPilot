from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from unittest.mock import DEFAULT, Mock, patch
from uuid import UUID

import pytest
from langchain_core.embeddings import Embeddings
from qdrant_client import QdrantClient, models

from backend.config import Settings
from backend.database import PointAlreadyExistsError, QdrantStore, open_store
from backend.retrieval import JobDocument, JobRetriever


@pytest.fixture
def client() -> Iterator[QdrantClient]:
    with closing(QdrantClient(":memory:")) as local:
        yield local


@pytest.fixture
def store(client: QdrantClient) -> QdrantStore:
    return QdrantStore(client, "jobs", 2)


@pytest.fixture
def embeddings() -> Mock:
    model = Mock(spec=Embeddings)
    model.embed_documents.return_value = [[1.0, 0.0]]
    model.embed_query.return_value = [1.0, 0.0]
    return model


def test_round_trip_preserves_id_and_excludes_link_from_model(
    store: QdrantStore, embeddings: Mock
) -> None:
    jobs = JobRetriever(store, embeddings, model="demo")
    key = UUID("ABCDABCD-1234-5678-9012-123456789012")
    job = JobDocument.model_validate(
        {
            "id": key.hex.upper(),
            "title": " FDE ",
            "description": " 现场集成\n上线验收 ",
            "city": " 深圳 ",
            "source_url": "https://jobs.example.org/4",
        }
    )
    assert job.id == str(key)
    assert jobs.search("测试") == []
    jobs.add(job)
    embeddings.embed_documents.assert_called_once_with(["FDE\n现场集成\n上线验收"])
    assert jobs.search(" 前沿部署 ", city=" 深圳 ") == [job]
    embeddings.embed_query.assert_called_with("前沿部署")
    with pytest.raises(PointAlreadyExistsError):
        jobs.add(job.model_copy(update={"description": "另一条记录"}))
    assert jobs.search("前沿部署") == [job]
    assert jobs.search("前沿部署", city="上海") == []


def test_filter_before_top_k_and_cosine_threshold(tmp_path: Path, embeddings: Mock) -> None:
    settings = Settings.model_validate(
        {
            "qdrant": {"path": tmp_path, "collection": "jobs"},
            "embedding": {"dimension": 2},
            "retrieval": {"top_k": 1},
        }
    )
    with open_store(settings) as store:
        jobs = JobRetriever(store, embeddings, model="demo")
        old = JobRetriever(store, embeddings, model="old")
        old.add(JobDocument(id=0, title="旧版", city="深圳", description="测试"))
        jobs.add(JobDocument(id=1, title="开发", city="上海", description="测试"))
        store.add(2, [1, 0], {"metadata": {"kind": "resume", "model": "demo", "city": "深圳"}})
        embeddings.embed_documents.side_effect = [[[3, 4]], [[-1, 0]]]
        first = JobDocument(id=3, title="算法", city="深圳", description="测试")
        second = JobDocument(id=4, title="交付", city="深圳", description="测试")
        jobs.add(first)
        jobs.add(second)
        assert jobs.search("测试", city="深圳") == [first]
        assert jobs.search("测试", city="深圳", limit=5) == [first, second]
        assert jobs.search("测试", city="深圳", limit=5, score_threshold=0) == [first]
        assert jobs.search("测试", city="深圳", score_threshold=0.7) == []
        assert [job.id for job in jobs.search("测试", limit=10)] == [1, 3, 4]


def test_missing_top_k_requires_explicit_limit(client: QdrantClient, embeddings: Mock) -> None:
    store = QdrantStore(client, "jobs", 2, default_limit=None)
    jobs = JobRetriever(store, embeddings, model="demo")
    job = JobDocument(id=2**64 - 1, title="工程师", description="部署")
    jobs.add(job)
    with pytest.raises(ValueError, match="retrieval.top_k"):
        jobs.search("部署")
    with pytest.raises(ValueError, match="limit"):
        jobs.search("部署", limit=True)
    embeddings.embed_query.assert_not_called()
    assert jobs.search("部署", limit=1) == [job]
    embeddings.embed_query.assert_called_once_with("部署")


@pytest.mark.parametrize(
    "change",
    [
        {"id": True},
        {"id": -1},
        {"id": 2**64},
        {"id": "invalid"},
        {"title": " "},
        {"description": ""},
        {"city": "\t"},
        {"title": 1},
        {"source_url": "ftp://test.invalid"},
        {"source_url": "https://user@test.invalid"},
        {"source_url": "https://test.invalid/?key=demo"},
        {"source_url": "https://test.invalid/#demo"},
        {"kind": "other"},
    ],
)
def test_reject_invalid_or_untrusted_fields(change: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        JobDocument.model_validate({"id": 1, "title": "测试", "description": "岗位", **change})


@pytest.mark.parametrize("threshold", [True, 1.1, -1.1, float("nan"), float("inf"), "0"])
def test_invalid_threshold_never_reaches_model(
    store: QdrantStore, embeddings: Mock, threshold: float
) -> None:
    with pytest.raises(ValueError, match="阈值"):
        JobRetriever(store, embeddings, model="demo").search("测试", score_threshold=threshold)
    embeddings.embed_query.assert_not_called()
    with pytest.raises(ValueError, match="阈值"):
        store.search([1, 0], score_threshold=threshold)


def test_bad_inputs_and_model_failures_are_not_empty_results(
    store: QdrantStore, embeddings: Mock
) -> None:
    jobs = JobRetriever(store, embeddings, model="demo")
    job = JobDocument(id=1, title="工程师", description="部署")
    with pytest.raises(ValueError):
        jobs.add(job.model_copy(update={"id": False}))
    embeddings.embed_documents.assert_not_called()
    for query, city, limit in ((" ", None, 1), ("测试", " ", 1), ("测试", None, 0)):
        with pytest.raises(ValueError):
            jobs.search(query, city=city, limit=limit)
    embeddings.embed_query.assert_not_called()
    embeddings.embed_documents.return_value = []
    with pytest.raises(ValueError):
        jobs.add(job)
    assert store.get(1) is None
    embeddings.embed_query.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        jobs.search("测试")
    embeddings.embed_query.assert_called_once()


@pytest.mark.parametrize(
    "change", [{"model": ["demo"]}, {"city": ["深圳"]}, {"title": "其他"}, {"source_url": "bad"}]
)
def test_corrupt_hit_is_rejected(
    store: QdrantStore, embeddings: Mock, change: dict[str, object]
) -> None:
    metadata = {"model": "demo", "kind": "job", "city": "深圳", "title": "开发", **change}
    store.add(1, [1, 0], {"page_content": "开发\n测试", "metadata": metadata})
    with pytest.raises(ValueError):
        JobRetriever(store, embeddings, model="demo").search("测试", city="深圳")


def test_unconfirmed_write_never_retries(
    client: QdrantClient, store: QdrantStore, embeddings: Mock
) -> None:
    jobs = JobRetriever(store, embeddings, model="demo")
    pending = models.UpdateResult(status=models.UpdateStatus.WAIT_TIMEOUT)
    with patch.object(client, "upsert", return_value=pending) as upsert:
        with pytest.raises(RuntimeError, match="核实"):
            jobs.add(JobDocument(id=1, title="工程师", description="部署"))
        upsert.assert_called_once()
    embeddings.embed_documents.assert_called_once()
    assert store.get(1) is None


def test_readback_timeout_leaves_one_recoverable_job(
    client: QdrantClient, store: QdrantStore, embeddings: Mock
) -> None:
    jobs = JobRetriever(store, embeddings, model="demo")
    job = JobDocument(id=1, title="工程师", description="部署")
    # 允许预读和本地写入，只让写入后的回读超时。
    with (
        patch.object(client, "upsert", wraps=client.upsert) as upsert,
        patch.object(
            client, "retrieve", wraps=client.retrieve, side_effect=[DEFAULT, TimeoutError]
        ) as retrieve,
    ):
        with pytest.raises(TimeoutError):
            jobs.add(job)
        upsert.assert_called_once()
        assert retrieve.call_count == 2
    embeddings.embed_documents.assert_called_once()
    assert store.get(job.id) is not None
    assert jobs.search("部署") == [job]


def test_query_timeout_propagates_and_does_not_change_results(
    client: QdrantClient, store: QdrantStore, embeddings: Mock
) -> None:
    jobs = JobRetriever(store, embeddings, model="demo")
    job = JobDocument(id=1, title="工程师", description="部署")
    jobs.add(job)
    with patch.object(client, "query_points", side_effect=TimeoutError) as search:
        with pytest.raises(TimeoutError):
            jobs.search("部署")
        search.assert_called_once()
    embeddings.embed_query.assert_called_once_with("部署")
    assert jobs.search("部署") == [job]


def test_concurrent_insert_has_one_winner(
    client: QdrantClient, store: QdrantStore, embeddings: Mock
) -> None:
    job = JobDocument(id=1, title="工程师", description="部署")
    ready = Barrier(4, timeout=5)

    def insert(_: int) -> bool:
        jobs = JobRetriever(store, embeddings, model="demo")
        ready.wait()
        try:
            jobs.add(job)
        except PointAlreadyExistsError:
            return False
        return True

    with (
        patch.object(client, "upsert", wraps=client.upsert) as upsert,
        ThreadPoolExecutor(max_workers=4) as pool,
    ):
        assert sum(pool.map(insert, range(4))) == 1
        upsert.assert_called_once()
    assert embeddings.embed_documents.call_count == 4
    assert JobRetriever(store, embeddings, model="demo").search("测试") == [job]
