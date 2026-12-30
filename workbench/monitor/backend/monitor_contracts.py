"""从监测台的 Pydantic 线协议生成前端声明，未覆盖的类型必须显式核对。"""

import argparse
import json
from pathlib import Path
from typing import Any

from .agent_settings_api import _AgentSettingsReply, _Selection
from .pilot_status import PilotStatus

TARGET = Path(__file__).resolve().parents[1] / "frontend" / "src" / "pilot-contracts.ts"


def _typescript(schema: dict[str, Any]) -> str:
    if "$ref" in schema:
        return str(schema["$ref"]).split("/")[-1].lstrip("_")
    if "anyOf" in schema:
        return " | ".join(map(_typescript, schema["anyOf"]))
    match schema["type"]:
        case "string" | "null":
            return str(schema["type"])
        case "integer":
            return "number"
        case "array":
            return f"Array<{_typescript(schema['items'])}>"
        case "object":
            keys = _typescript(schema["propertyNames"])
            return f"Record<{keys}, {_typescript(schema['additionalProperties'])}>"
    raise ValueError("请核对新增的监测接口类型")


def render_contracts() -> str:
    """GET 返回默认字段，POST 按校验模式标注可省略字段。"""
    lines = ["// 由 python -m workbench.monitor.backend.monitor_contracts 生成，请勿手改。"]
    definitions: dict[str, dict[str, Any]] = {}
    for model in (_AgentSettingsReply, _Selection, PilotStatus):
        schema = model.model_json_schema(
            mode="validation" if model is _Selection else "serialization"
        )
        for key, item in schema.pop("$defs", {}).items():
            if definitions.setdefault(key, item) != item:
                raise ValueError(f"同名定义不一致 {key}")
        definitions[model.__name__] = schema
    for key, item in definitions.items():
        name = key.lstrip("_")
        if "enum" in item:
            values = name[0].lower() + name[1:] + "s"
            lines.append(f"export const {values} = {json.dumps(item['enum'])} as const")
            lines.append(f"export type {name} = typeof {values}[number]")
        elif props := item.get("properties"):
            fields = []
            for field, spec in props.items():
                if "enum" in spec:
                    values = field + "s"
                    lines.append(f"export const {values} = {json.dumps(spec['enum'])} as const")
                    value = f"typeof {values}[number]"
                else:
                    value = _typescript(spec)
                optional = (
                    "?" if key == _Selection.__name__ and field not in item["required"] else ""
                )
                fields.append(f"  {field}{optional}: {value}")
            lines.extend([f"export type {name} = {{", *fields, "}"])
        else:
            lines.append(f"export type {name} = {_typescript(item)}")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    content = render_contracts()
    if parser.parse_args().check:
        if TARGET.read_text(encoding="utf-8") != content:
            parser.error("监测接口声明已过期，请重新生成")
    else:
        TARGET.write_text(content, encoding="utf-8", newline="\n")
