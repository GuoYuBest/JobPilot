"""工作台宿主提供范围和角色。检索结果仅包含证据位置，不携带源码。"""

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class RetrievalRequest(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    task: str = Field(min_length=1)
    role: Literal[
        "project_manager",
        "backend_developer",
        "frontend_developer",
        "test_engineer",
        "code_reviewer",
    ]
    scope: tuple[str, ...]
    use_gemma: bool = False
    expand_keywords: bool = True
    select_definitions: bool = True
    max_results: int = Field(default=10, ge=1, le=20)

    @field_validator("task")
    @classmethod
    def _check_task(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("缺少本轮任务")
        return value


type Status = Literal["found", "partial", "ambiguous", "not_found", "failed"]


@dataclass(frozen=True)
class Match:
    name: str
    line: int
    end: int
    relation: str
    is_interface: bool = False
    endpoints: tuple[str, ...] = ()


@dataclass(frozen=True)
class RetrievalResult:
    status: Status
    matches: tuple[Match, ...]
    missing: tuple[str, ...]
    searched: tuple[str, ...]
    elapsed_ms: float
    model_calls: int
    model_failures: int
    model_tokens: int | None
    model_usage_reports: int = 0
    static_reason: Literal["route", "exact", "few", "ambiguous"] | None = None

    @property
    def needs_codex(self) -> bool:
        return self.status != "found"
