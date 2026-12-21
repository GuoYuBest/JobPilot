"""本机开发知识检索。索引只保存版本和向量，显示内容始终从当前来源读取。"""

import logging
from contextlib import closing
from threading import Lock
from time import perf_counter
from typing import Literal
from uuid import UUID

from langchain_core.embeddings import Embeddings
from pydantic import BaseModel
from qdrant_client import QdrantClient, models

from backend.config.settings import EmbeddingSettings
from backend.embedding.bge_embeddings import BgeEmbeddings, _load_encoder
from workbench.logger import log_event
from workbench.retrieval.section_retriever import _extract_terms

from . import sources, usage
from .sources import Entry

_COLLECTION = "development_lessons"
_SIZE = 512
_lock = Lock()


class Hit(Entry):
    score: float
    keyword: float
    semantic: float | None


class Results(BaseModel):
    items: list[Hit]
    skipped: int
    mode: Literal["empty", "keyword", "hybrid"]


def _encoder() -> Embeddings:
    return _load_encoder(
        EmbeddingSettings(model=BgeEmbeddings.MODEL_NAME, dimension=_SIZE, device="cpu")
    ).model


def _confirm(result: models.UpdateResult) -> None:
    if result.status != models.UpdateStatus.COMPLETED:
        raise RuntimeError("知识索引变更未确认")


def _vectors(entries: list[Entry], query: str | None) -> dict[str, float]:
    path = usage.home() / "vectors"
    if path.resolve() != path.absolute():
        raise OSError("知识索引不能重定向")
    with closing(QdrantClient(path=str(path))) as db:
        if not db.collection_exists(_COLLECTION):
            db.create_collection(
                _COLLECTION,
                vectors_config=models.VectorParams(size=_SIZE, distance=models.Distance.COSINE),
            )
        versions = {e.id: sources.digest(BgeEmbeddings.REVISION, e.version) for e in entries}
        saved: dict[str, object] = {}
        offset: int | str | None = None
        while True:
            page, next_id = db.scroll(
                _COLLECTION, limit=256, offset=offset, with_payload=True, with_vectors=False
            )
            for p in page:
                saved[UUID(str(p.id)).hex] = (p.payload or {}).get("version")
            if next_id is None:
                break
            offset = str(next_id)
        stale = list(saved.keys() - versions.keys())
        if stale:
            _confirm(
                db.delete(
                    _COLLECTION, points_selector=models.PointIdsList(points=[*stale]), wait=True
                )
            )
        changed = [e for e in entries if versions[e.id] != saved.get(e.id)]
        if not changed and (not query or not entries):
            return {}
        model = _encoder()
        for start in range(0, len(changed), 32):
            group = changed[start : start + 32]
            vectors = model.embed_documents([e.passage[:400] for e in group])
            points = [
                models.PointStruct(id=e.id, vector=v, payload={"version": versions[e.id]})
                for e, v in zip(group, vectors, strict=True)
            ]
            _confirm(db.upsert(_COLLECTION, points=points, wait=True))
        if not query or not entries:
            return {}
        matches = db.query_points(
            _COLLECTION,
            query=model.embed_query(query),
            limit=min(len(entries), 40),
            with_payload=True,
        ).points
        scores = {}
        for point in matches:
            key = UUID(str(point.id)).hex
            if key in versions and (point.payload or {}).get("version") == versions[key]:
                scores[key] = min(1.0, max(-1.0, point.score))
        if not scores:
            raise RuntimeError("向量来源版本无法确认")
        return scores


def timed_read(query: str) -> tuple[Results, float]:
    """仅开发查询计时，包含等待、同步和降级，不计启动及反馈。"""
    started = perf_counter()
    result = read(query)
    return result, (perf_counter() - started) * 1000


def read(query: str | None = None) -> Results:
    if query is not None:
        if len(query) > 200:
            raise ValueError("检索文本过长")
        query = sources.checked(query)
    with _lock:
        entries, skipped = sources.catalog()
        scores: dict[str, float] = {}
        mode: Literal["hybrid", "keyword", "empty"] = "hybrid"
        try:
            scores = _vectors(entries, query)
        except Exception as exc:
            mode = "keyword"
            log_event("knowledge.unavailable", "向量检索不可用，使用关键词", level=logging.WARNING)
            logging.getLogger("uvicorn.monitor").warning(
                "开发向量检索降级 | type=%s", type(exc).__name__
            )
        # 首次加载模型可能耗时较长，返回前再次确认未撤回、未过期。
        current, invalid = sources.catalog()
        active = {(e.id, e.version) for e in current}
        entries = [e for e in entries if (e.id, e.version) in active]
        skipped = max(skipped, invalid)
        if not entries:
            return Results(items=[], skipped=skipped, mode="empty")
        terms = _extract_terms(query or "", expand_context=False)
        adjustment = usage.votes() if query else {}
        hits = []
        for entry in entries:
            overlap = terms & _extract_terms(entry.passage, expand_context=False)
            keyword = len(overlap) / max(1, len(terms))
            semantic = scores.get(entry.id)
            if query and not (
                (len(overlap) >= 2 and keyword >= 0.08)
                or (overlap and keyword >= 0.4)
                or (semantic is not None and semantic >= 0.72 and (overlap or semantic >= 0.82))
            ):
                continue
            score = keyword if semantic is None else 0.45 * keyword + 0.55 * max(0.0, semantic)
            if query:
                score += adjustment.get(entry.version, 0.0)
            hits.append(
                Hit(
                    **entry.model_dump(),
                    keyword=keyword,
                    semantic=semantic,
                    score=min(1.0, max(0.0, score)),
                )
            )
        if query:
            hits.sort(key=lambda h: (-h.score, h.id))
            hits = hits[:5]
        return Results(items=hits, skipped=skipped, mode=mode)
