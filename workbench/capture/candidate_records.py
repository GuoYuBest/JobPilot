"""日常样本的一次只读快照和按调用配对的审核材料。"""

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, repr=False)
class SourceRun:
    run: str
    alias: str
    resume: bool
    metadata: str
    outcome: str | None
    records: tuple[str, ...]


@dataclass(frozen=True, repr=False)
class Candidate:
    run: str
    decision: str
    request_id: str
    metadata: dict[str, Any]
    candidate: dict[str, Any]
    result: dict[str, Any]
    uses: list[dict[str, Any]]
    feedback: dict[str, Any]
    signals: list[str]

    @property
    def key(self) -> str:
        return f"{self.run}.{self.decision}"

    @property
    def original(self) -> str | None:
        messages = self.result["messages"]
        return str(messages[2]["content"]) if len(messages) == 3 else None
