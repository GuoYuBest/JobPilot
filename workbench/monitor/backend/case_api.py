"""本机开发错误复盘。浏览器不能创建来源、指定路径或更改采集。"""

import logging
import re
import sqlite3
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from workbench.capture.candidate_review import ReviewConflictError
from workbench.capture.candidates import CandidateNotFoundError, InvalidReviewError
from workbench.capture.cases import CaseAction, process_case
from workbench.workflow.task_store import TASK_ID_PATTERN, read_repair_task

from .case_history import read_history
from .json_body import read_json_body

_LIST = "/api/cases"
_DETAIL = f"{_LIST}/detail"
_REVIEW = f"{_LIST}/review"
CASE_ROUTES = frozenset({_LIST, _DETAIL, _REVIEW})
_logger = logging.getLogger("uvicorn.monitor")


class _Lookup(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    id: str = Field(pattern=r"^(?:[el]-)?[a-f0-9]{32}$")


def _linked_repair_id(detail: dict[str, object]) -> str | None:
    request_id = detail.get("request_id")
    if (
        detail.get("origin") != "workbench"
        or not isinstance(request_id, str)
        or not re.fullmatch(TASK_ID_PATTERN, request_id)
    ):
        return None
    try:
        task = read_repair_task(request_id)
    except (ValueError, OSError, sqlite3.Error) as error:
        _logger.warning("关联修复任务无法读取 | type=%s", type(error).__name__)
        return None
    if (
        task is not None
        and (origin := task.repair_origin) is not None
        and origin.request_id == request_id
        and origin.case_id == detail.get("id")
    ):
        return task.request_id
    return None


def _respond(
    directory: Path | None, reports: Path, body: _Lookup | CaseAction | None = None
) -> JSONResponse:
    if directory is None:
        raise HTTPException(503, "独立日志服务不访问本机案例库。")
    try:
        if isinstance(body, CaseAction):
            return JSONResponse(process_case(body))
        data = read_history(directory, body.id if body else None, reports=reports)
        if body is not None and (repair_id := _linked_repair_id(data)) is not None:
            data = {**data, "repair_request_id": repair_id}
        return JSONResponse(data)
    except CandidateNotFoundError:
        raise HTTPException(404, "案例不存在或已过期。") from None
    except ReviewConflictError:
        raise HTTPException(409, "案例状态或来源已变化，请刷新核对。") from None
    except InvalidReviewError:
        raise HTTPException(
            422, "请核对独立核验人、真实来源与同一请求下的已通过纠正样本。"
        ) from None
    except (
        OSError,
        RuntimeError,
        sqlite3.Error,
        ValueError,
        TypeError,
        LookupError,
        OverflowError,
    ) as error:
        _logger.error("本机案例不可用 | type=%s", type(error).__name__)
        raise HTTPException(503, "案例读写异常，请先核对当前记录，勿重复提交。") from None


def create_case_router(*, directory: Path | None, reports: Path) -> APIRouter:
    router = APIRouter()

    @router.get(_LIST)
    async def read_cases() -> JSONResponse:
        return await run_in_threadpool(_respond, directory, reports)

    @router.post(_DETAIL)
    async def read_case(request: Request) -> JSONResponse:
        body = await read_json_body(
            request,
            _Lookup,
            max_bytes=1024,
            too_large="请求超过 1 KiB。",
            invalid="请核对案例编号。",
        )
        return await run_in_threadpool(_respond, directory, reports, body)

    @router.post(_REVIEW)
    async def save_case(request: Request) -> JSONResponse:
        body = await read_json_body(
            request,
            CaseAction,
            max_bytes=32768,
            too_large="请求超过 32 KiB。",
            invalid="请核对案例字段、证据和来源，勿填写敏感信息。",
        )
        return await run_in_threadpool(_respond, directory, reports, body)

    return router
