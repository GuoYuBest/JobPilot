"""工作台宿主传递的原生 Codex 会话身份。"""

from dataclasses import dataclass, field
from re import fullmatch
from typing import Annotated, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

type _TokenCount = Annotated[int, Field(ge=0, lt=2**63)]


class NativeThreadUsage(BaseModel):
    """已核实的累计用量及最后一次响应的上下文大小。"""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    input_tokens: _TokenCount
    cached_input_tokens: _TokenCount
    output_tokens: _TokenCount
    context_tokens: _TokenCount
    reasoning_output_tokens: _TokenCount | None = None
    cache_write_input_tokens: _TokenCount | None = None

    @model_validator(mode="after")
    def check_totals(self) -> Self:
        if not (
            0 < self.context_tokens <= self.input_tokens + self.output_tokens
            and self.cached_input_tokens <= self.input_tokens
            and (self.cache_write_input_tokens or 0) <= self.input_tokens
        ):
            raise ValueError("原生角色会话用量超出有效范围")
        return self


def check_thread_id(value: object) -> str:
    """只接受 App Server 生成的标准 UUID。"""
    if not isinstance(value, str) or len(value) != 36 or str(UUID(value)) != value:
        raise ValueError("无法核实 Codex 角色会话编号")
    return value


@dataclass(slots=True, repr=False)
class NativeRoleThread:
    """仅由可信调度入口构造，供一次已记录的生产角色调用使用。"""

    resume_thread_id: str | None = None
    resume_authority: str | None = None
    resume_usage: NativeThreadUsage | None = None
    register_frontend_check: bool = False
    confirmed_thread_id: str | None = field(default=None, init=False)
    confirmed_authority: str | None = field(default=None, init=False)
    confirmed_usage: NativeThreadUsage | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        if (
            self.resume_thread_id is None
            and self.resume_authority is None
            and self.resume_usage is None
        ):
            return
        check_thread_id(self.resume_thread_id)
        if (
            self.resume_authority is None
            or fullmatch(r"[0-9a-f]{64}", self.resume_authority) is None
        ):
            raise ValueError("无法核实 Codex 角色会话权限来源")

    def confirm(self, thread_id: str, authority: str, usage: NativeThreadUsage | None) -> None:
        """答复和退出均已核实时，交给调度器核验与持久化。"""
        if self.confirmed_thread_id is not None:
            raise ValueError("Codex 角色会话回执已登记")
        self.confirmed_thread_id = thread_id
        self.confirmed_authority = authority
        self.confirmed_usage = usage
