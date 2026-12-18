"""在宿主 Node 子进程中索引内存快照，只接受可回查的坐标和引用。"""

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from workbench.retrieval.code_index import Symbol

_SCRIPT = Path(__file__).resolve().with_name("typescript-index.ts")
_NAME = re.compile(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*", re.ASCII)


class _Boundary(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class _Http(_Boundary):
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD", "?"]
    path: str = Field(pattern=r"^/api/[-a-zA-Z0-9_./{}]+$", max_length=256)


class _Entry(_Boundary):
    name: str
    start: int = Field(ge=1)
    end: int = Field(ge=1)
    kind: Literal[
        "function", "class", "interface", "type", "method", "variable", "test", "enum", "module"
    ]
    refs: list[str]
    calls: list[str]
    http: list[_Http]


class _Reply(_Boundary):
    symbols: list[_Entry]
    errors: list[str]
    duplicates: list[str]


@dataclass
class TypeScriptIndex:
    symbols: dict[str, Symbol]
    interfaces: set[str]
    requests: dict[str, list[tuple[str, str]]]
    duplicates: set[str]
    errors: set[str]


def _invoke(sources: dict[str, str]) -> _Reply:
    executable = shutil.which("node")
    if not executable:
        raise OSError("缺少 Node.js")
    node = Path(executable).resolve(strict=True)
    if node.is_relative_to(_SCRIPT.parents[2]) or node.is_relative_to(Path.cwd()):
        raise OSError("不接受工作区内的 Node.js")
    # 不继承 NODE_OPTIONS、NODE_PATH、模型凭据等，也不从待检索项目选择脚本。
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
    completed = subprocess.run(
        [str(node), "--experimental-strip-types", str(_SCRIPT)],
        cwd=_SCRIPT.parent,
        env=env,
        input=json.dumps(sources, ensure_ascii=False).encode(),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=12,
    )
    return _Reply.model_validate_json(completed.stdout)


def read_typescript(sources: dict[str, str]) -> TypeScriptIndex:
    """仅在确有 TS 快照时启动。任何协议异常都放弃该批结果，保留 Python 索引。"""
    if not sources:
        return TypeScriptIndex({}, set(), {}, set(), set())
    try:
        reply = _invoke(sources)
        errors = set(reply.errors)
        if not errors <= sources.keys():
            raise ValueError
        lines = {
            path: text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
            for path, text in sources.items()
            if path not in errors
        }
        duplicates = set(reply.duplicates)
        result = TypeScriptIndex({}, set(), {}, duplicates, errors)
        names = {entry.name for entry in reply.symbols}
        if len(names) != len(reply.symbols) or names & duplicates:
            raise ValueError
        for name in names | duplicates:
            path, _, qualified = name.partition(":")
            if path not in lines or not _NAME.fullmatch(qualified):
                raise ValueError
        for entry in reply.symbols:
            name = entry.name
            rows = lines[name.partition(":")[0]]
            if not entry.start <= entry.end <= len(rows):
                raise ValueError
            refs = frozenset(entry.refs)
            calls = frozenset(entry.calls)
            if not calls <= refs <= names:
                raise ValueError
            result.symbols[name] = Symbol(
                name,
                entry.start,
                entry.end,
                "\n".join(rows[entry.start - 1 : entry.end]),
                f"{name} {entry.kind}",
                refs,
                calls,
            )
            if entry.kind in {"interface", "type", "enum"}:
                result.interfaces.add(name)
            if entry.http:
                result.requests[name] = [(h.method, h.path) for h in entry.http]
        return result
    except (OSError, ValueError, subprocess.SubprocessError):
        return TypeScriptIndex({}, set(), {}, set(), set(sources))
