"""为意图识别和角色回执生成紧凑的 Pydantic 契约。"""

import json
from functools import lru_cache
from typing import override

from pydantic import BaseModel
from pydantic.json_schema import GenerateJsonSchema, JsonSchemaMode


class _OutputSchema(GenerateJsonSchema):
    @override
    def field_title_should_be_set(self, schema: object) -> bool:
        return False


@lru_cache(maxsize=16)
def render_output_schema(
    contract: type[BaseModel], *, mode: JsonSchemaMode = "serialization"
) -> str:
    """保留根契约标识，省略自动字段标题和重复定义标题。"""
    schema = contract.model_json_schema(mode=mode, schema_generator=_OutputSchema)
    for name, definition in schema.get("$defs", {}).items():
        if definition.get("title") == name:
            del definition["title"]
    return json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
