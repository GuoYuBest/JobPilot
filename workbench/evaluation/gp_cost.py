"""GP 工程计量。只在请求内比对指纹，回执中只保留计数。"""

from hashlib import sha256
from typing import Literal, Self

from langchain_core.messages import BaseMessage
from langchain_core.messages.utils import count_tokens_approximately
from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, PrivateAttr, model_validator

_EMPTY = count_tokens_approximately([""])


class _Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)


class TurnCost(_Record):
    phase: Literal["intent", "document", "breakdown", "task", "repair", "test", "review"]
    input_tokens: NonNegativeInt
    input_chars: NonNegativeInt
    repeated_chars: NonNegativeInt
    repeated_estimate: NonNegativeInt
    elapsed_ms: float = Field(ge=0)


class GpCost(_Record):
    turns: list[TurnCost] = Field(default_factory=list, max_length=128)
    reads: NonNegativeInt = 0
    repeated_reads: NonNegativeInt = 0
    cross_role_reads: NonNegativeInt = 0
    catalogs: NonNegativeInt = 0
    repeated_catalogs: NonNegativeInt = 0
    catalog_reuses: NonNegativeInt = 0
    tool_text_bytes: NonNegativeInt = 0
    tool_calls: NonNegativeInt = 0
    tool_failures: NonNegativeInt = 0
    tool_ms: float = Field(default=0, ge=0)
    _lines: set[bytes] = PrivateAttr(default_factory=set)
    _files: dict[str, set[str]] = PrivateAttr(default_factory=dict)
    _catalogs: set[bytes] = PrivateAttr(default_factory=set)

    @model_validator(mode="after")
    def validate_counts(self) -> Self:
        if (
            not self.cross_role_reads <= self.repeated_reads <= self.reads
            or not self.repeated_catalogs <= self.catalogs <= self.tool_calls - self.tool_failures
            or (self.catalog_reuses and not self.catalogs)
            or any(t.repeated_chars > t.input_chars for t in self.turns)
        ):
            raise ValueError("工程计数不一致")
        return self

    def record_turn(
        self, phase: str, messages: list[BaseMessage], inputs: int, elapsed_ms: float
    ) -> None:
        # 同轮内重复不计。保留行尾差异，避免把相似行误认为相同。
        current: set[bytes] = set()
        duplicate = []
        chars = 0
        for message in messages:
            chars += len(message.text)
            for line in message.text.splitlines(keepends=True):
                digest = sha256(line.encode()).digest()
                if digest in self._lines:
                    duplicate.append(line)
                current.add(digest)
        repeated = "".join(duplicate)
        self.turns.append(
            TurnCost.model_validate(
                dict(
                    phase=phase,
                    input_tokens=inputs,
                    input_chars=chars,
                    repeated_chars=len(repeated),
                    repeated_estimate=count_tokens_approximately([repeated]) - _EMPTY,
                    elapsed_ms=round(elapsed_ms, 2),
                )
            )
        )
        self._lines.update(current)

    def record_selection(self, role: str, paths: list[str]) -> None:
        # read_limit 只返回不可变初版，文件维度计数与工具批次数分开。
        for path in paths:
            roles = self._files.setdefault(path, set())
            self.reads += 1
            self.repeated_reads += int(bool(roles))
            self.cross_role_reads += int(bool(roles - {role}))
            roles.add(role)

    def record_tool(self, name: str, value: object, elapsed_ms: float, *, failed: bool) -> None:
        self.tool_calls += 1
        self.tool_failures += int(failed)
        self.tool_ms += elapsed_ms
        if not failed and isinstance(value, str):
            encoded = value.encode()
            self.tool_text_bytes += len(encoded)
            if name == "inspect_code":
                digest = sha256(encoded).digest()
                self.catalogs += 1
                self.repeated_catalogs += int(digest in self._catalogs)
                self._catalogs.add(digest)
