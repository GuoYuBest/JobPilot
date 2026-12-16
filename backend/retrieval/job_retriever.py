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
    StringConstraints,
    TypeAdapter,
)
from qdrant_client import models

from backend.config.settings import SourceUrl
from backend.database import QdrantStore
from backend.database.qdrant_store import PointId, normalize_point_id
from backend.embedding import BgeEmbeddings
from backend.job_parser import ParsedJob, ParsedJobs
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
    source_url: SourceUrl | None = None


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


def _select_job(parsed: ParsedJobs, index: int | None) -> tuple[int, ParsedJob]:
    if not isinstance(parsed, ParsedJobs) or not parsed.jobs:
        raise ValueError("没有可入库的解析岗位")
    if index is None:
        if parsed.kind != "detail":
            raise ValueError("列表页须明确指定 job_index")
        index = 0
    if type(index) is not int or not 0 <= index < len(parsed.jobs):
        raise ValueError("job_index 必须是有效的岗位序号")
    return index, parsed.jobs[index]


def _prepare_snapshot(
    parsed: ParsedJobs, snapshot_id: PointId, job_index: int | None, embeddings: BgeEmbeddings
) -> tuple[JobDocument, list[str], dict[str, object]]:
    index, job = _select_job(parsed, job_index)
    conflicts = job.conflicts
    if {"title", "responsibilities", "requirements"}.intersection(conflicts):
        raise ValueError("标题、职责或要求存在冲突，请先核对原文")
    if not job.title.value:
        raise ValueError("岗位缺少标题")
    sections = []
    for name, heading, field in (
        ("responsibilities", "岗位职责", job.responsibilities),
        ("requirements", "任职要求", job.requirements),
    ):
        if value := field.value:
            source = next(item.source for item in field.evidence if item.value == value)
            sections.append((name, heading, value, source))
    if not sections:
        # description 可能是整页正文，不能用来自动补齐未授权的字段。
        raise ValueError("岗位缺少职责和任职要求")
    snapshot = JobDocument(
        id=snapshot_id,
        title=job.title.value,
        description="\n".join(f"{heading}\n{value}" for _, heading, value, _ in sections),
        city=None if "city" in conflicts else job.city.value,
        source_url=parsed.source_url,
    )
    texts = []
    chunks = []
    for name, heading, value, source in sections:
        prefix = f"{snapshot.title}\n{heading}\n"
        for start, part in embeddings.split_document_with_offsets(value, prefix=prefix):
            texts.append(prefix + part)
            end = start + len(part)
            chunks.append({"field": name, "source": source, "start": start, "end": end})
    metadata: dict[str, object] = {
        "job_index": index,
        "conflicts": list(conflicts),
        "chunks": chunks,
    }
    for key in ("job_id", "company", "salary", "education", "experience"):
        metadata[key] = None if key in conflicts else getattr(job, key).value
    return snapshot, texts, metadata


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
        self._add_snapshot(job, {}, None)

    def add_parsed(
        self, parsed: ParsedJobs, *, snapshot_id: PointId, job_index: int | None = None
    ) -> int:
        """仅索引选定岗位的标题、职责和要求，完成单点回读后返回分段数。"""
        with log_operation(_logger, "岗位切分", expected=(ValueError,)) as stats:
            if not self._store.is_multivector:
                raise ValueError("解析岗位需要专用的多向量集合")
            if not isinstance(self._embeddings, BgeEmbeddings):
                raise ValueError("解析岗位需要本机 BGE 的实际分词器")
            job, texts, metadata = _prepare_snapshot(
                parsed, snapshot_id, job_index, self._embeddings
            )
            stats["分段数"] = len(texts)
        self._add_snapshot(job, metadata, texts)
        return len(texts)

    def _add_snapshot(
        self, job: JobDocument, metadata: dict[str, object], texts: list[str] | None
    ) -> None:
        document = Document(
            page_content=f"{job.title}\n{job.description}",
            metadata={
                **metadata,
                **self._scope,
                **job.model_dump(mode="json", exclude={"id", "description"}),
            },
        )
        if texts is None:
            texts = [document.page_content]
        vectors = self._embeddings.embed_documents(texts)
        if len(vectors) != len(texts):
            raise ValueError("岗位分段数与向量条数不符")
        payload = document.model_dump(mode="json", include={"page_content", "metadata"})
        self._store.add_vectors(job.id, vectors, payload)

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
