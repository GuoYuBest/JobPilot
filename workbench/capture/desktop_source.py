"""桌面直接开发的来源和补录契约。只记录自述证据，不推断正确答案。"""

import hashlib
import re
import unicodedata
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from workbench.tools.tool_scope import PRIVATE_KEY, SECRET_LINE

from .candidate_records import Candidate
from .session import alias

type _Hash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type _Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
_PENDING = '{"status":"desktop_pending","label":"unverified"}'
_EXCLUDED = re.compile(
    r"(?i)(?:jp|gp)[\s_-]*\d{3}|评测|评估题|盲测|留出|基准题|题库|参考答案|隐藏测试|"
    r"evaluation|benchmark|holdout|(?:^|\W)swe(?:\W|$)|"
    r"[\w.+-]+@[\w.-]+|(?:\d[ -]?){11}|https?://|(?:cookie|token|密钥|密码)\s*[:=]"
)


def check_text(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text)
    if (
        not normalized.isprintable()
        or _EXCLUDED.search(normalized)
        or SECRET_LINE.search(normalized)
        or PRIVATE_KEY.search(normalized)
    ):
        raise ValueError("含有受限内容")
    return text


class _Input(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class DesktopTask(_Input):
    task: _Text
    files: list[str] = Field(min_length=1, max_length=8)
    real_task: bool

    @field_validator("task")
    @classmethod
    def check_task(cls, text: str) -> str:
        return check_text(text)

    @field_validator("real_task")
    @classmethod
    def require_daily_task(cls, value: bool) -> bool:
        if not value:
            raise ValueError("仅限确认的日常开发")
        return value

    @field_validator("files")
    @classmethod
    def check_files(cls, names: list[str]) -> list[str]:
        from workbench.tools.retrieval_scope import is_public_source

        if len(set(names)) != len(names):
            raise ValueError("重复路径")
        for name in names:
            check_text(name)
            if (
                not name.startswith("workbench/")
                or not is_public_source(name)
                or re.search(
                    r"(?i)(?:^|[/._-])(?:tests?|spec|fixtures?|demo|quiz|eval|swe|blind|hidden)"
                    r"(?:[/._-]|$)",
                    name,
                )
            ):
                raise ValueError("非公开生产源码")
        return names


class DesktopSource(DesktopTask):
    version: Literal[3]
    source: Literal["desktop"]
    request_id: _Hash
    revision: str = Field(pattern=r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$")
    snapshots: dict[str, _Hash]
    stages: dict[str, bool]

    def check_cards(self, item: Candidate) -> None:
        cards = item.candidate["candidates"]
        if (
            self.files != list(self.snapshots)
            or self.stages != {"b": True}
            or item.candidate["stage"] != "b"
            or item.candidate.get("subject") != self.task
            or item.candidate.get("call") is not None
            or not 1 <= len(cards) <= 8
            or len(set(cards)) != len(cards)
            or any(check_text(card).partition(":")[0] not in self.snapshots for card in cards)
        ):
            raise ValueError("旁路来源不匹配")


class DesktopEvidence(_Input):
    used: list[Annotated[int, Field(ge=1, le=8)]] = Field(max_length=8)
    outside: bool
    development: _Text
    testing: _Text
    review: _Text

    @field_validator("development", "testing", "review")
    @classmethod
    def check_evidence(cls, value: str) -> str:
        return check_text(value)

    def check_usage(self, count: int) -> None:
        if len(set(self.used)) != len(self.used) or any(i > count for i in self.used):
            raise ValueError("实际使用的候选编号无效")


class DesktopError(_Input):
    stage: Literal["development", "test", "review", "delivery"]
    message: _Text
    category: Literal["python_check", "batch_read"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @field_validator("message")
    @classmethod
    def check_message(cls, value: str) -> str:
        return check_text(value)


type DesktopErrors = Annotated[list[DesktopError], Field(min_length=1, max_length=16)]


class ErrorReport(_Input):
    task: _Text
    real_task: bool
    errors: DesktopErrors

    @field_validator("task")
    @classmethod
    def check_task(cls, value: str) -> str:
        return check_text(value)

    @field_validator("real_task")
    @classmethod
    def require_real(cls, value: bool) -> bool:
        if not value:
            raise ValueError("仅限日常任务")
        return value


class ReportSource(ErrorReport):
    source: Literal["desktop_report"]
    version: Literal[4]
    request_id: _Hash
    revision: str = Field(pattern=r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$")


class Completion(_Input):
    run: str = Field(pattern=r"^[a-f0-9]{32}$")
    request_id: _Hash
    evidence: DesktopEvidence
    errors: DesktopErrors | None = None


def desktop_request(thread: str, revision: str, task: str) -> str:
    """同一桌面会话、起点和任务只调用一次，换文件列表也不能重复发起。"""
    return hashlib.sha256(f"desktop/v1/{alias(thread)}/{revision}/{task}".encode()).hexdigest()
