"""只读最近一次 JobPilot 自建代码评测，页面不能指定文件或启动执行。"""

import logging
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
REPORT_NAME = "swe-latest.json"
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


def read_swe(directory: Path) -> SweSnapshot:
    try:
        raw = read_snapshot(directory / REPORT_NAME, 4 * 1024 * 1024)
        return SweSnapshot(
            report=SweReport.model_validate(parse_unique_json(raw.decode("utf-8-sig")))
        )
    except FileNotFoundError:
        return SweSnapshot(report=None)
    except (OSError, ValueError, RuntimeError) as error:
        _logger.error("代码评测报告不可用 | type=%s", type(error).__name__)
        raise HTTPException(503, "无法核实本机代码评测报告，请检查后刷新。") from None
