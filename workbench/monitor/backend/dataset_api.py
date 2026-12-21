"""本机错误案例的通用选材训练集。生成和下载分开，不能指定文件、模型或提示。"""

import hashlib
import json
import logging
import sqlite3
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock, Thread
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from backend.config.settings import CodexModel
from workbench.capture.candidate_review import ReviewConflictError
from workbench.knowledge import usage
from workbench.knowledge.dataset_generator import TOPICS, Example, generate_dataset
from workbench.models.codex_workspace import configured_codex_model
from workbench.tools.file_snapshot import read_snapshot

from .dataset_sources import Inventory, inventory
from .json_body import parse_unique_json, read_json_body

_PATH = "/api/cases/dataset"
_DOWNLOAD = _PATH + "/download"
DATASET_ROUTES = frozenset({_PATH, _DOWNLOAD})
_logger = logging.getLogger("uvicorn.monitor")
_lock = Lock()
_active: Path | None = None
_MESSAGES = {
    "idle": "按全库通用错误类别生成，未提交原始内容。",
    "running": "Codex 正在筛选通用问题并编写独立样本，可离开页面。",
    "ready": "合成候选已通过格式和脱敏检查，语义待核验。未启动训练。",
    "empty": "当前没有适合导出的通用样本。",
    "stale": "来源已变化，请按当前记录生成新版。",
    "failed": "生成结果未通过校验，没有可导出的样本。未自动重试。",
    "unknown": "未取得可靠的生成回执，请先核对，未自动重试。",
}


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class _Start(_Strict):
    action: Literal["generate"]


class _Download(_Strict):
    version: str = Field(pattern=r"^[a-f0-9]{64}$")


class _Batch(_Strict):
    source: str = Field(pattern=r"^[a-f0-9]{64}$")
    created_at: str
    model: CodexModel
    status: Literal["running", "ready", "empty", "failed", "unknown"]
    examples: list[Example] = Field(default_factory=list, max_length=12)

    @property
    def version(self) -> str:
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()


def _save(path: Path, batch: _Batch, *, reserve: bool = False) -> None:
    raw = batch.model_dump_json().encode()
    if reserve:
        with path.open("xb") as file:
            file.write(raw)
        return
    # 先写同目录临时文件，异常时原占位仍在，重启也不会重复调用。
    temp = path.with_suffix(f".{uuid4().hex}.tmp")
    file = temp.open("xb")
    try:
        with file:
            file.write(raw)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _read(path: Path, data: Inventory) -> _Batch | None:
    try:
        raw = read_snapshot(path, 1024 * 1024)
    except FileNotFoundError:
        return None
    batch = _Batch.model_validate(parse_unique_json(raw.decode("utf8")))
    categories = {e.category for e in batch.examples}
    if (
        batch.source != data.digest
        or (batch.status == "ready") != bool(batch.examples)
        or len(categories) != len(batch.examples)
        or not categories <= data.topics.keys()
    ):
        raise ValueError("导出回执与来源不符")
    return batch


def _generate(path: Path, batch: _Batch, counts: dict[str, int]) -> None:
    global _active
    try:
        result = generate_dataset(counts, model=batch.model)
        batch.examples = result
        batch.status = "ready" if result else "empty"
    except ValueError:
        batch.status = "failed"
        _logger.warning("训练集候选校验未通过")
    except Exception as exc:
        batch.status = "unknown"
        _logger.error("训练集回执未确认 | type=%s", type(exc).__name__)
    finally:
        with _lock:
            try:
                _save(path, batch)
                _logger.info(
                    "训练集生成结束 | status=%s | count=%d", batch.status, len(batch.examples)
                )
            except OSError:
                _logger.error("训练集回执未保存")
            finally:
                _active = None


def _begin(path: Path, data: Inventory) -> _Batch:
    global _active
    if _active is not None:
        raise HTTPException(409, "已有生成任务，请等待其结束。")
    batch = _Batch(
        source=data.digest,
        created_at=datetime.now(UTC).isoformat(),
        model=configured_codex_model(),
        status="running" if data.topics else "empty",
    )
    path.parent.mkdir(mode=0o700, exist_ok=True)
    _save(path, batch, reserve=True)
    if data.topics:
        _active = path
        try:
            Thread(
                target=_generate,
                args=(path, batch.model_copy(), data.topics),
                name="case-dataset",
                daemon=False,
            ).start()
        except RuntimeError:
            _active = None
            raise
        _logger.info("训练集生成开始 | categories=%d", len(data.topics))
    return batch


def _response(
    directory: Path | None, reports: Path, body: _Start | _Download | None = None
) -> Response:
    if directory is None:
        raise HTTPException(503, "独立日志服务不访问本机案例库。")
    try:
        data = inventory(directory, reports)
        folder = usage.home(create=isinstance(body, _Start)) / "datasets"
        if folder.resolve() != folder.absolute():
            raise OSError("导出目录不可重定向")
        path = folder / f"{data.digest}.json"
        with _lock:
            batch = _read(path, data)
            if isinstance(body, _Start) and not batch:
                batch = _begin(path, data)
            if isinstance(body, _Download):
                if not batch or batch.status != "ready" or batch.version != body.version:
                    raise HTTPException(409, "来源或生成版本已变化，请刷新核对。")
                filename = f"jobpilot-gemma-{batch.version[:12]}.jsonl"
                return Response(
                    "".join(
                        json.dumps({"messages": e.messages}, ensure_ascii=False) + "\n"
                        for e in batch.examples
                    ).encode(),
                    media_type="application/x-ndjson",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'},
                )
            status: str = (
                batch.status
                if batch
                else ("stale" if folder.exists() and any(folder.glob("*.json")) else "idle")
            )
            if status == "running" and path != _active:
                status = "unknown"
            counts = Counter(e.category for e in batch.examples) if batch else Counter()
            return JSONResponse(
                dict(
                    status=status,
                    version=batch.version if batch else None,
                    created_at=batch.created_at if batch else None,
                    model=batch.model if batch else None,
                    total=sum(data.sources.values()),
                    sources=data.sources,
                    excluded=data.excluded,
                    incomplete=data.incomplete,
                    invalid=data.invalid,
                    samples=sum(counts.values()),
                    topics=[
                        dict(key=k, title=TOPICS[k], count=data.topics[k], generated=counts[k])
                        for k in sorted(data.topics)
                    ],
                    message=_MESSAGES[status],
                )
            )
    except (
        OSError,
        sqlite3.Error,
        ReviewConflictError,
        ValueError,
        TypeError,
        RuntimeError,
        LookupError,
        RecursionError,
        OverflowError,
    ) as exc:
        _logger.error("训练集来源或回执不可用 | type=%s", type(exc).__name__)
        raise HTTPException(503, "无法核实来源或回执，请刷新核对，勿重复提交。") from None


def create_dataset_router(*, directory: Path | None, reports: Path) -> APIRouter:
    router = APIRouter()

    @router.get(_PATH)
    async def status() -> Response:
        return await run_in_threadpool(_response, directory, reports)

    @router.post(_PATH)
    async def generate(request: Request) -> Response:
        body = await read_json_body(
            request,
            _Start,
            max_bytes=512,
            too_large="请求超过 512 字节。",
            invalid="请核对生成操作。",
        )
        return await run_in_threadpool(_response, directory, reports, body)

    @router.post(_DOWNLOAD)
    async def download(request: Request) -> Response:
        body = await read_json_body(
            request,
            _Download,
            max_bytes=512,
            too_large="请求超过 512 字节。",
            invalid="请核对训练集版本。",
        )
        return await run_in_threadpool(_response, directory, reports, body)

    return router
