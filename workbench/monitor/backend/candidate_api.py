"""真实日常候选的本机浏览和人工审核。仅单条明细返回原文。"""

import logging
import sqlite3

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, model_validator
from starlette.concurrency import run_in_threadpool

from workbench.capture.candidate_review import Action, ReviewConflictError
from workbench.capture.candidates import (
    CandidateId,
    CandidateNotFoundError,
    InvalidReviewError,
    list_candidates,
    process_candidate,
)

from .json_body import read_json_body

_LIST = "/api/candidates"
_DETAIL = f"{_LIST}/detail"
_REVIEW = f"{_LIST}/review"
CANDIDATE_ROUTES = frozenset({_LIST, _DETAIL, _REVIEW})
_logger = logging.getLogger("uvicorn.monitor")


class _Detail(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    id: CandidateId


class _Review(_Detail):
    review: Action

    @model_validator(mode="before")
    @classmethod
    def split_review(cls, data: object) -> object:
        # 页面以一个对象提交，编号以外的所有字段交给 CLI 的严格审核契约。
        if isinstance(data, dict):
            fields = data.copy()
            return {"id": fields.pop("id", None), "review": fields}
        return data


def _respond(enabled: bool, body: _Detail | None = None) -> JSONResponse:
    if not enabled:
        raise HTTPException(503, "独立日志服务不访问本机样本库。")
    try:
        if body is None:
            return JSONResponse(list_candidates())
        action = body.review if isinstance(body, _Review) else None
        return JSONResponse(process_candidate(body.id, action=action))
    except CandidateNotFoundError:
        raise HTTPException(404, "未找到有效候选，请检查编号、来源及保留期。") from None
    except ReviewConflictError:
        raise HTTPException(409, "候选版本或状态已变化，请重新查看明细。") from None
    except InvalidReviewError:
        raise HTTPException(422, "请核对原答复、纠正答案格式及独立核验人。") from None
    except (OSError, RuntimeError, sqlite3.Error, ValueError, TypeError, LookupError) as error:
        _logger.error("本机候选审核不可用 | type=%s", type(error).__name__)
        raise HTTPException(503, "本机审核读写异常，请先核对当前记录，勿重复提交。") from None


def create_candidate_router(*, enabled: bool) -> APIRouter:
    router = APIRouter()

    @router.get(_LIST)
    async def read_candidates() -> JSONResponse:
        return await run_in_threadpool(_respond, enabled)

    @router.post(_DETAIL)
    async def read_detail(request: Request) -> JSONResponse:
        body = await read_json_body(
            request,
            _Detail,
            max_bytes=1024,
            too_large="候选明细请求超过 1 KiB。",
            invalid="请核对候选编号。",
        )
        return await run_in_threadpool(_respond, enabled, body)

    @router.post(_REVIEW)
    async def save_review(request: Request) -> JSONResponse:
        body = await read_json_body(
            request,
            _Review,
            max_bytes=1024 * 1024,
            too_large="候选审核请求超过 1 MiB。",
            invalid="请核对编号、操作、版本和审核字段。",
        )
        return await run_in_threadpool(_respond, enabled, body)

    return router
