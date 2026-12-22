"""为意图识别和角色回执生成紧凑的 Pydantic 契约。"""

import json
from functools import lru_cache
from typing import override

from pydantic import BaseModel, create_model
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


@lru_cache(maxsize=16)
def role_output_type(record: type[BaseModel]) -> type[BaseModel]:
    """为模型入口创建独立契约，沿用已核实记录的公共字段和约束。"""
    return create_model(
        record.__name__,
        __base__=record,
        __doc__=record.__doc__,
        __module__=__name__,
    )


def render_role_schema(record: type[BaseModel], *, mode: JsonSchemaMode = "serialization") -> str:
    return render_output_schema(role_output_type(record), mode=mode)


def parse_role_output[T: BaseModel](record: type[T], reply: str) -> T:
    """先核对本轮模型契约，再显式转换为独立于模型的宿主记录。"""
    response = role_output_type(record).model_validate_json(reply)
    return record.model_validate(
        response.model_dump(
            mode="python", by_alias=True, include=set(record.model_fields), exclude_unset=True
        )
    )
