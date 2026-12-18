"""同源 JSON 接口共享的流式限长、重复字段检查及请求校验。"""

import json

from fastapi import HTTPException, Request
from pydantic import BaseModel


def _unique(fields: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(fields)
    if len(result) != len(fields):
        raise ValueError("重复字段")
    return result


def parse_unique_json(text: str) -> object:
    return json.loads(text, object_pairs_hook=_unique)


async def read_json_body[T: BaseModel](
    request: Request,
    model: type[T],
    *,
    max_bytes: int,
    too_large: str,
    invalid: str,
) -> T:
    raw = bytearray()
    async for block in request.stream():
        if len(raw) + len(block) > max_bytes:
            raise HTTPException(413, too_large)
        raw.extend(block)
    try:
        return model.model_validate(parse_unique_json(raw.decode("utf-8-sig")))
    except (ValueError, RecursionError):
        raise HTTPException(422, invalid) from None
