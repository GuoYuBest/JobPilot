"""本机桌面 Codex 的检索与反馈。标准输入只接受单次严格 JSON。"""

import json
import sys
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter

from workbench.capture.desktop import _context
from workbench.capture.session import alias
from workbench.monitor.backend.json_body import parse_unique_json

from . import sources, usage

type _Id = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]


class _Command(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class _Lookup(_Command):
    action: Literal["search"]
    query: str = Field(min_length=1, max_length=200)
    trigger: usage.Trigger = "manual"


class _Vote(_Command):
    action: Literal["feedback"]
    receipt: _Id
    id: _Id | None
    vote: Literal["helpful", "unhelpful", "unused"]


def execute(data: object) -> dict[str, object]:
    thread, _ = _context(report=True)
    owner = alias("desktop-knowledge/" + thread)
    command = TypeAdapter(_Lookup | _Vote).validate_python(data)
    if isinstance(command, _Lookup):
        from .search import timed_read

        result, latency_ms = timed_read(command.query)
        offered = result.items[:3]
        receipt = usage.record(
            owner, offered, provided=True, latency_ms=latency_ms, trigger=command.trigger
        )
        return {
            "receipt": receipt,
            "mode": result.mode,
            "skipped": result.skipped,
            "items": [h.model_dump() for h in offered],
        }
    entry = None
    if command.id:
        entry = next(e for e in sources.catalog()[0] if e.id == command.id)
    usage.respond(owner, command.receipt, entry, command.vote)
    return {"status": "recorded"}


def main() -> int:
    try:
        raw = sys.stdin.buffer.read(2049)
        if len(raw) > 2048:
            raise ValueError("输入过长")
        response = execute(parse_unique_json(raw.decode("utf-8-sig")))
        print(json.dumps(response, ensure_ascii=False))
        return 0
    except Exception as exc:
        print(json.dumps({"status": "unconfirmed", "error": type(exc).__name__}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
