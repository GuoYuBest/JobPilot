"""工作台临时会话身份校验及历史回执的用量契约。"""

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
