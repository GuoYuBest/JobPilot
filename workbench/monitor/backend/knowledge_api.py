"""仅本机可读的开发知识目录和检索。"""

import logging
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import AfterValidator, BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from workbench.knowledge.sources import checked

from .json_body import read_json_body

_LIST = "/api/knowledge"
_SEARCH = "/api/rag/search"
KNOWLEDGE_ROUTES = (_LIST, _SEARCH)


class _Query(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    query: Annotated[str, Field(min_length=1, max_length=200), AfterValidator(checked)]


def _read(query: str | None = None) -> dict[str, Any]:
    from workbench.knowledge import search, usage

    try:
        result = search.read(query)
        body = result.model_dump()
        if query is None:
            body["stats"] = usage.stats()
            body["items"] = [
                item.model_dump(exclude={"keyword", "score", "semantic"}) for item in result.items
            ]
        return body
    except Exception as exc:
        logging.getLogger("uvicorn.monitor").error("知识来源不可用 | type=%s", type(exc).__name__)
        raise HTTPException(503, "知识来源无法核实，已停止返回旧记录。") from None


def create_knowledge_router(*, enabled: bool) -> APIRouter:
    router = APIRouter()

    @router.get(_LIST)
    async def knowledge() -> dict[str, Any]:
        if not enabled:
            raise HTTPException(503, "独立日志服务不访问开发知识。")
        return await run_in_threadpool(_read)

    @router.post(_SEARCH)
    async def search(request: Request) -> dict[str, Any]:
        if not enabled:
            raise HTTPException(503, "独立日志服务不访问开发知识。")
        body = await read_json_body(
            request,
            _Query,
            max_bytes=2048,
            too_large="输入过长",
            invalid="请输入 1–200 字单行开发问题，排除敏感内容与评测资料。",
        )
        return await run_in_threadpool(_read, body.query)

    return router
