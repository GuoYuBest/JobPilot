"""一个实例对应一个使用余弦距离的 Qdrant 集合，客户端生命周期由调用方管理。"""

import logging
import math
from collections.abc import Sequence
from numbers import Real
from threading import Lock
from typing import cast, override
from uuid import UUID

from langchain_core.callbacks import CallbackManagerForRetrieverRun
from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings
from langchain_core.retrievers import BaseRetriever
from langchain_core.runnables import Runnable
from langchain_qdrant import QdrantVectorStore
from pydantic import ConfigDict, JsonValue, TypeAdapter, ValidationError
from qdrant_client import QdrantClient, models
from qdrant_client.common.version_check import parse_version

from backend.config.settings import Count, validate_collection_name
from backend.logger import get_logger, log_operation, log_run
from backend.vector_validation import measure_vector_norm

_logger = get_logger("database")

type PointId = int | str
type Payload = dict[str, object]

_COUNT = TypeAdapter(Count)
_PAYLOAD = TypeAdapter(
    dict[str, JsonValue],
    config=ConfigDict(strict=True, allow_inf_nan=False, hide_input_in_errors=True),
)


class PointAlreadyExistsError(ValueError):
    """新增时发现点 ID 已存在。"""


def normalize_point_id(point_id: PointId) -> PointId:
    """业务文档与原始向量接口共用相同的点 ID 校验和 UUID 规范化规则。"""
    if isinstance(point_id, str):
        parsed = UUID(point_id)
        # UUID() 本身会忽略任意位置的连字符，删除时必须拒绝拼写错误的 ID。
        if point_id.lower() in (parsed.hex, str(parsed)):
            return str(parsed)
    if type(point_id) is int and 0 <= point_id < 2**64:
        return point_id
    raise ValueError("点 ID 必须是无符号 64 位整数或 UUID 字符串")


def _validate_positive_int(value: int, name: str) -> int:
    try:
        return _COUNT.validate_python(value)
    except ValidationError:
        raise ValueError(f"{name} 必须是正整数") from None


def _validate_score_threshold(value: float | None) -> None:
    if value is not None and (
        isinstance(value, bool) or not isinstance(value, Real) or not -1 <= value <= 1
    ):
        raise ValueError("余弦相似度阈值必须在 [-1, 1] 范围内")


def _check_write(result: models.UpdateResult) -> None:
    if result.status != models.UpdateStatus.COMPLETED:
        raise RuntimeError(f"Qdrant 未确认写入完成，请核实数据。状态为 {result.status}")


def _validate_payload(payload: Payload) -> None:
    """入库前拒绝会被 JSON 序列化静默改写的数据。"""
    try:
        _PAYLOAD.validate_python(payload)
    except ValidationError:
        # 即使隐藏字段值，原始校验错误也可能包含敏感的字段名。
        raise ValueError("payload 必须是有效的 JSON 对象，字段名必须是字符串") from None


class QdrantStore:
    """对单个集合执行同步 CRUD、分页和相似度检索。"""

    def __init__(
        self,
        client: QdrantClient,
        collection: str,
        vector_size: int,
        *,
        default_limit: int | None = 10,
        is_multivector: bool = False,
    ) -> None:
        with log_operation(_logger, "Qdrant 连接检查", expected=(ValueError,)):
            self._client = client
            self._add_lock = Lock()
            self._collection = validate_collection_name(collection)
            self._vector_size = _validate_positive_int(vector_size, "vector_size")
            if not isinstance(is_multivector, bool):
                raise ValueError("is_multivector 必须为布尔值")
            self._is_multivector = is_multivector
            self._default_limit = (
                _validate_positive_int(default_limit, "default_limit")
                if default_limit is not None
                else None
            )

            # 老版本服务可能忽略 update_mode，导致新增时覆盖同 ID 的已有记录。
            version = client.info().version
            if parse_version(version)[:2] < (1, 17):
                raise RuntimeError(f"需要 Qdrant 1.17 或更高版本，当前为 {version}")

        with log_operation(_logger, "Qdrant 集合初始化") as stats:
            multi_config = (
                models.MultiVectorConfig(comparator=models.MultiVectorComparator.MAX_SIM)
                if is_multivector
                else None
            )
            is_created = False
            if not client.collection_exists(collection):
                is_created = client.create_collection(
                    collection,
                    vectors_config=models.VectorParams(
                        size=self._vector_size,
                        distance=models.Distance.COSINE,
                        multivector_config=multi_config,
                    ),
                )
            params = client.get_collection(collection).config.params
            vectors = params.vectors
            if (
                not isinstance(vectors, models.VectorParams)
                or vectors.size != self._vector_size
                or vectors.distance != models.Distance.COSINE
                or vectors.multivector_config != multi_config
                or vectors.datatype not in (None, models.Datatype.FLOAT32)
                or params.sparse_vectors
            ):
                raise ValueError(
                    f"集合 {collection} 需要 {self._vector_size} 维无名 float32 余弦向量，"
                    f"is_multivector={is_multivector}"
                )
            stats["新建集合"] = is_created

    @property
    def is_multivector(self) -> bool:
        """集合是否按一个点对应多个向量、取最高相似度的方式检索。"""
        return self._is_multivector

    def _normalize_vector(self, vector: Sequence[float]) -> list[float]:
        # 在转换为 Qdrant 的 float32 前归一化，避免极端值溢出或被舍入为全零。
        norm = measure_vector_norm(vector, self._vector_size)
        return [float(v) / norm for v in vector]

    def _write(
        self,
        point_id: PointId,
        vectors: Sequence[Sequence[float]],
        payload: Payload,
        mode: models.UpdateMode,
    ) -> None:
        key = normalize_point_id(point_id)
        _validate_payload(payload)
        if not vectors or (not self.is_multivector and len(vectors) != 1):
            raise ValueError("向量条数与集合模式不符")
        values = [self._normalize_vector(vector) for vector in vectors]
        point = models.PointStruct(
            id=key, vector=values if self.is_multivector else values[0], payload=payload
        )
        if mode == models.UpdateMode.INSERT_ONLY and self._client.retrieve(
            self._collection, ids=[key], with_payload=False, with_vectors=False
        ):
            raise PointAlreadyExistsError(f"点 {key} 已存在")
        result = self._client.upsert(self._collection, points=[point], update_mode=mode, wait=True)
        _check_write(result)
        # Qdrant 会静默跳过不满足写入条件的点。核对最终内容，避免只凭完成状态报成功。
        saved = self._retrieve(key)
        if saved is None:
            if mode == models.UpdateMode.UPDATE_ONLY:
                raise KeyError(key)
            raise RuntimeError("未读到新增记录，请核实写入结果")
        stored = cast(list[list[float]], saved.vector if self.is_multivector else [saved.vector])
        if (
            saved.payload != payload
            or not isinstance(stored, list)
            or len(stored) != len(values)
            or any(
                not isinstance(row, list)
                or len(row) != self._vector_size
                or not math.dist(row, expected) <= 1e-5
                for row, expected in zip(stored, values, strict=True)
            )
        ):
            raise RuntimeError("写入后核对不一致，请检查数据及并发写入")

    def add(
        self, point_id: PointId, vector: Sequence[float], payload: Payload | None = None
    ) -> None:
        """只新增，不覆盖已有点。"""
        self.add_vectors(point_id, [vector], payload)

    def add_vectors(
        self, point_id: PointId, vectors: Sequence[Sequence[float]], payload: Payload | None = None
    ) -> None:
        """一次条件新增一个点及其所有向量。单向量集合只允许一行。"""
        # 同一进程并发新增完全相同的载荷时，仅靠回读无法判断由谁插入。
        with self._add_lock, log_operation(_logger, "新增向量", expected=(ValueError,)):
            self._write(
                point_id, vectors, {} if payload is None else payload, models.UpdateMode.INSERT_ONLY
            )

    def _retrieve(self, key: PointId) -> models.Record | None:
        points = self._client.retrieve(
            self._collection, ids=[key], with_payload=True, with_vectors=True
        )
        return points[0] if points else None

    def get(self, point_id: PointId) -> models.Record | None:
        """按 ID 读取向量和完整载荷，未找到时返回 None。"""
        with log_operation(
            _logger, "查询向量", level=logging.DEBUG, expected=(ValueError,)
        ) as stats:
            point = self._retrieve(normalize_point_id(point_id))
            stats["是否命中"] = point is not None
            return point

    def update(self, point_id: PointId, vector: Sequence[float], payload: Payload) -> None:
        """整体替换已有点的向量和载荷，未找到时抛出 KeyError。"""
        with log_operation(_logger, "更新向量", expected=(ValueError, KeyError)):
            self._write(point_id, [vector], payload, models.UpdateMode.UPDATE_ONLY)

    def delete(self, point_id: PointId) -> None:
        """按 ID 删除，重复删除不报错。"""
        with log_operation(_logger, "删除向量", expected=(ValueError,)):
            key = normalize_point_id(point_id)
            _check_write(self._client.delete(self._collection, points_selector=[key], wait=True))

    def scroll(
        self,
        *,
        limit: int = 20,
        offset: PointId | None = None,
        query_filter: models.Filter | None = None,
    ) -> tuple[list[models.Record], PointId | None]:
        """按 ID 顺序返回一页载荷及下一页游标。"""
        with log_operation(
            _logger, "分页查询", level=logging.DEBUG, expected=(ValueError,)
        ) as stats:
            points, cursor = self._client.scroll(
                self._collection,
                scroll_filter=query_filter,
                limit=_validate_positive_int(limit, "limit"),
                offset=None if offset is None else normalize_point_id(offset),
                with_payload=True,
                with_vectors=False,
            )
            stats["记录数"] = len(points)
            if cursor is None or isinstance(cursor, int | str):
                return points, cursor
            return points, str(cursor)

    def _resolve_search_limit(self, limit: int | None) -> int:
        if limit is None:
            limit = self._default_limit
        if limit is None:
            raise ValueError("请配置 retrieval.top_k 或在检索时传入 limit")
        return _validate_positive_int(limit, "limit")

    def search(
        self,
        vector: Sequence[float],
        *,
        limit: int | None = None,
        query_filter: models.Filter | None = None,
        score_threshold: float | None = None,
    ) -> list[models.ScoredPoint]:
        """按余弦相似度从高到低返回命中记录，不传输原始向量。"""
        with log_operation(_logger, "向量检索", expected=(ValueError,)) as stats:
            limit = self._resolve_search_limit(limit)
            _validate_score_threshold(score_threshold)
            points = self._query_points(vector, limit, query_filter, score_threshold)
            stats["命中数"] = len(points)
            return points

    def _query_points(
        self,
        vector: Sequence[float],
        limit: int,
        query_filter: models.Filter | None,
        score_threshold: float | None,
    ) -> list[models.ScoredPoint]:
        values = self._normalize_vector(vector)
        return self._client.query_points(
            self._collection,
            query=[values] if self.is_multivector else values,
            limit=limit,
            query_filter=query_filter,
            score_threshold=score_threshold,
            with_payload=True,
            with_vectors=False,
        ).points

    def as_langchain(self, embeddings: Embeddings) -> QdrantVectorStore:
        """复用集合创建原生 LangChain 接口。其 add_documents 对同 ID 执行覆盖写入。"""
        if self.is_multivector:
            raise ValueError("多向量集合请用 add_vectors 和 as_retriever")
        with log_operation(_logger, "LangChain 向量接口初始化", level=logging.DEBUG):
            return QdrantVectorStore(
                client=self._client,
                collection_name=self._collection,
                embedding=embeddings,
                # 集合已在构造时验证，避免仅为推断维度就调用一次外部嵌入模型。
                validate_collection_config=False,
            )

    def as_retriever(
        self,
        embeddings: Embeddings,
        *,
        limit: int | None = None,
        query_filter: models.Filter | None = None,
        score_threshold: float | None = None,
    ) -> Runnable[str, list[Document]]:
        """为原生检索器绑定召回数量、Qdrant 过滤条件、余弦阈值和安全日志。"""
        limit = self._resolve_search_limit(limit)
        _validate_score_threshold(score_threshold)
        if self.is_multivector:
            return _MultiVectorRetriever(
                store=self,
                embeddings=embeddings,
                limit=limit,
                query_filter=query_filter,
                score_threshold=score_threshold,
            ).with_listeners(on_end=log_run, on_error=log_run)
        options: dict[str, object] = {"k": limit}
        if score_threshold is not None:
            options["score_threshold"] = score_threshold
        if query_filter is not None:
            options["filter"] = query_filter
        retriever = self.as_langchain(embeddings).as_retriever(search_kwargs=options)
        return retriever.with_listeners(on_end=log_run, on_error=log_run)


class _MultiVectorRetriever(BaseRetriever):
    """官方稠密检索器发送一维向量。多向量集合需要单行查询矩阵。"""

    store: QdrantStore
    embeddings: Embeddings
    limit: int
    query_filter: models.Filter | None
    score_threshold: float | None

    @override
    def _get_relevant_documents(
        self, query: str, *, run_manager: CallbackManagerForRetrieverRun
    ) -> list[Document]:
        points = self.store._query_points(
            self.embeddings.embed_query(query), self.limit, self.query_filter, self.score_threshold
        )
        return [
            QdrantVectorStore._document_from_point(
                point, self.store._collection, "page_content", "metadata"
            )
            for point in points
        ]
