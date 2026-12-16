"""将岗位快照转换为 LangChain 文档，按记录类型和嵌入模型隔离检索。"""

import logging
from typing import Annotated

from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings
from langsmith import tracing_context
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    HttpUrl,
    StringConstraints,
    TypeAdapter,
    field_validator,
)
from qdrant_client import models

from backend.config.settings import WebUrl
from backend.database import QdrantStore
from backend.database.qdrant_store import PointId, normalize_point_id
from backend.embedding import BgeEmbeddings
from backend.logger import get_logger, log_operation, use_error_listener

type _Text = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1)]
_TEXT = TypeAdapter(_Text, config=ConfigDict(hide_input_in_errors=True))
_KIND = "job"
_logger = get_logger("retrieval")


class JobDocument(BaseModel):
    """可由点 ID 回查的岗位快照。来源链接仅用于追溯，不参与向量化。"""

    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        frozen=True,
        revalidate_instances="always",
        hide_input_in_errors=True,
    )

    id: Annotated[PointId, AfterValidator(normalize_point_id)]
    title: _Text
    description: _Text
    city: _Text | None = None
    source_url: WebUrl | None = None

    @field_validator("source_url")
    @classmethod
    def _validate_source_url(cls, url: HttpUrl | None) -> HttpUrl | None:
        if url is not None and (url.query is not None or url.fragment is not None):
            raise ValueError("请使用不含查询参数和片段的公开岗位链接")
        return url


def _read_job(document: Document, scope: dict[str, str]) -> JobDocument:
    metadata = document.metadata
    # Qdrant 的 MatchValue 也会命中含目标值的数组，不能将其当成单个模型或城市。
    if any(metadata.get(key) != value for key, value in scope.items()):
        raise ValueError("检索结果与岗位过滤条件不符")
    title = metadata.get("title")
    if not isinstance(title, str) or not document.page_content.startswith(title + "\n"):
        raise ValueError("岗位标题与文档内容不一致")
    return JobDocument.model_validate(
        {
            "id": metadata.get("_id"),
            "title": title,
            "description": document.page_content[len(title) + 1 :],
            "city": metadata.get("city"),
            "source_url": metadata.get("source_url"),
        }
    )


class JobRetriever:
    """复用宿主提供的连接和向量模型，不保存本次查询及其结果。"""

    def __init__(self, store: QdrantStore, embeddings: Embeddings, *, model: str) -> None:
        self._store = store
        self._embeddings = embeddings
        self._scope = {"kind": _KIND, "model": _TEXT.validate_python(model)}
        if isinstance(embeddings, BgeEmbeddings):
            if self._scope["model"] != embeddings.MODEL_NAME:
                raise ValueError("岗位模型标识与已加载的嵌入模型不一致")
            self._scope["revision"] = embeddings.REVISION

    def add(self, job: JobDocument) -> None:
        """按点 ID 严格新增岗位。向量和载荷由数据库回读核验。"""
        job = JobDocument.model_validate(job)
        document = Document(
            page_content=f"{job.title}\n{job.description}",
            metadata={
                **self._scope,
                **job.model_dump(mode="json", exclude={"id", "description"}),
            },
        )
        vectors = self._embeddings.embed_documents([document.page_content])
        if len(vectors) != 1:
            raise ValueError("单条岗位必须对应一个向量")
        payload = document.model_dump(mode="json", include={"page_content", "metadata"})
        self._store.add(job.id, vectors[0], payload)

    def search(
        self,
        query: str,
        *,
        city: str | None = None,
        limit: int | None = None,
        score_threshold: float | None = None,
    ) -> list[JobDocument]:
        """返回按相似度降序排列的岗位。无命中返回空列表，检索和校验错误向上抛出。"""
        query = _TEXT.validate_python(query)
        scope = self._scope.copy()
        if city is not None:
            scope["city"] = _TEXT.validate_python(city)
        query_filter = models.Filter(
            must=[
                models.FieldCondition(key=f"metadata.{key}", match=models.MatchValue(value=value))
                for key, value in scope.items()
            ]
        )
        retriever = self._store.as_retriever(
            self._embeddings,
            query_filter=query_filter,
            limit=limit,
            score_threshold=score_threshold,
        )
        with tracing_context(enabled=False), use_error_listener():
            documents = retriever.invoke(query)
        with log_operation(_logger, "岗位结果校验", level=logging.DEBUG):
            return [_read_job(document, scope) for document in documents]
