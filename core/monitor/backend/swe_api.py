"""只读本机已发布的 SWE 评测，页面不能指定文件或启动执行。"""

import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal, Self

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from core.development.swe_usage import StageName
from core.development.task_store import TASK_ID_PATTERN

from .json_body import parse_unique_json
from .json_snapshot import read_snapshot

SWE_PATH = "/api/swe"
SWE_HISTORY_PATH = "/api/swe/history"
REPORT_NAME = "swe-latest.json"
ROUND_ID = re.compile(r"swe-[a-z0-9-]{1,70}")
ARCHIVE_PREFIX = "swe-history-"
_REPORT_BYTES = 4 * 1024 * 1024
_HISTORY_BYTES = 16 * 1024 * 1024
_logger = logging.getLogger("uvicorn.monitor")
_Id = Annotated[str, Field(pattern="^[A-Za-z0-9-]{1,80}$")]
_Commit = Annotated[str, Field(pattern="^[0-9a-f]{40}$")]
_Count = Annotated[int, Field(ge=0, le=2**53 - 1)]


class _Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class Stage(_Record):
    stage: StageName
    elapsed_ms: _Count
    input_tokens: _Count
    cached_input_tokens: _Count
    output_tokens: _Count
    responses: int = Field(ge=1, le=2**53 - 1)


class Outcome(_Record):
    status: Literal["resolved", "unresolved", "error", "blocked"]
    elapsed_ms: _Count
    input_tokens: _Count | None
    output_tokens: _Count | None
    fixed: _Count | None
    retained: _Count | None
    reason: str = Field(pattern=r"\S", max_length=400)
    request_id: Annotated[str, Field(pattern=f"^{TASK_ID_PATTERN}$")] | None
    stages: list[Stage] | None = Field(
        default=None, min_length=1, max_length=7, exclude_if=lambda v: v is None
    )

    @model_validator(mode="after")
    def _validate_stages(self) -> Self:
        rows = self.stages
        if rows is not None and (
            len({r.stage for r in rows}) != len(rows)
            or any(r.cached_input_tokens > r.input_tokens for r in rows)
            or sum(r.elapsed_ms for r in rows) > self.elapsed_ms
            or sum(r.input_tokens for r in rows) != self.input_tokens
            or sum(r.output_tokens for r in rows) != self.output_tokens
        ):
            raise ValueError("分阶段用量与本题不符")
        return self


class SweCase(_Record):
    id: _Id
    title: str = Field(pattern=r"\S", max_length=120)
    requirement: str = Field(pattern=r"\S", max_length=4000)
    base: _Commit
    reference: _Commit
    red: int = Field(ge=1, le=2**53 - 1)
    green: int = Field(ge=1, le=2**53 - 1)
    direct: Outcome | None
    platform: Outcome | None

    @model_validator(mode="after")
    def _validate_results(self) -> Self:
        for result in (self.direct, self.platform):
            if result is None:
                continue
            if (result.fixed is not None and result.fixed > self.red) or (
                result.retained is not None and result.retained > self.green
            ):
                raise ValueError("通过数超过用例数")
            if result.status in ("resolved", "unresolved"):
                if result.fixed is None or result.retained is None:
                    raise ValueError("缺少验收或回归结果")
                passed = result.fixed == self.red and result.retained == self.green
                if passed != (result.status == "resolved"):
                    raise ValueError("解决状态与测试结果不符")
        return self


class SweReport(_Record):
    version: int = Field(ge=1, le=1)
    id: _Id
    created: str = Field(pattern=r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|\+00:00)$")
    model: str = Field(pattern=r"\S", max_length=160)
    cases: list[SweCase] = Field(min_length=1, max_length=100)

    @field_validator("created")
    @classmethod
    def _valid_time(cls, value: str) -> str:
        datetime.fromisoformat(value)
        return value

    @model_validator(mode="after")
    def _unique_cases(self) -> Self:
        if len({case.id for case in self.cases}) != len(self.cases):
            raise ValueError("评测题号重复")
        return self


class SweSnapshot(_Record):
    report: SweReport | None


class SweHistory(_Record):
    reports: list[SweReport]
    skipped: _Count


def load_report(path: Path, max_bytes: int = _REPORT_BYTES) -> SweReport:
    raw = read_snapshot(path, min(_REPORT_BYTES, max_bytes))
    return SweReport.model_validate(parse_unique_json(raw.decode("utf-8-sig")))


def read_swe(directory: Path) -> SweSnapshot:
    try:
        return SweSnapshot(report=load_report(directory / REPORT_NAME))
    except FileNotFoundError:
        return SweSnapshot(report=None)
    except (OSError, ValueError, RuntimeError) as error:
        _logger.error("代码评测报告不可用 | type=%s", type(error).__name__)
        raise HTTPException(503, "无法核实本机代码评测报告，请检查后刷新。") from None


def read_swe_history(directory: Path) -> SweHistory:
    """只枚举宿主指定的日志目录。优先读取最新快照，单个坏文件不影响其余轮次。"""
    skipped = 0
    files: list[tuple[bool, int, Path, int]] = []
    try:
        if directory.resolve() != directory.absolute():
            raise OSError("历史记录目录不能经过链接")
        for path in directory.iterdir():
            is_latest = path.name == REPORT_NAME
            if not is_latest and not (
                path.name.startswith(ARCHIVE_PREFIX)
                and path.suffix == ".json"
                and ROUND_ID.fullmatch(path.stem.removeprefix(ARCHIVE_PREFIX))
            ):
                continue
            try:
                info = path.lstat()
                files.append((is_latest, info.st_mtime_ns, path, info.st_size))
            except OSError:
                skipped += 1
    except FileNotFoundError:
        return SweHistory(reports=[], skipped=0)
    except (OSError, RuntimeError) as error:
        _logger.error("代码评测历史目录不可用 | type=%s", type(error).__name__)
        raise HTTPException(503, "无法读取本机代码评测历史。") from None

    by_id: dict[str, SweReport] = {}
    remaining = _HISTORY_BYTES
    for is_latest, _, path, size in sorted(files, reverse=True):
        round_id = path.stem.removeprefix(ARCHIVE_PREFIX)
        if not is_latest and round_id in by_id:
            continue
        if size > min(remaining, _REPORT_BYTES):
            skipped += 1
            continue
        remaining -= size
        try:
            report = load_report(path, size)
            if not is_latest and report.id != round_id:
                raise ValueError("历史记录编号不符")
            by_id[report.id] = report
        except (OSError, ValueError, RuntimeError):
            skipped += 1
    if skipped:
        _logger.warning("代码评测历史未载入 | count=%d", skipped)
    reports = sorted(
        by_id.values(), key=lambda r: (datetime.fromisoformat(r.created), r.id), reverse=True
    )
    return SweHistory(reports=reports, skipped=skipped)
