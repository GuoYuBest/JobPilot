"""受信宿主提供固定工具集，只在角色对应或更窄的 Codex 沙箱执行。"""

import inspect
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from functools import cache, partial
from pathlib import Path
from typing import Any

from langchain_core.tools import StructuredTool
from langsmith import tracing_context
from pydantic import BaseModel, ConfigDict, ValidationError, create_model

from core.logger.tool_names import TOOL_SUBTYPES

from . import check_tools, source_tools
from .tool_scope import PRIVATE_KEY, ToolError, check_path, source_scope

_TOOLS: dict[Callable[..., str], str] = {
    source_tools.search_files: "按相对路径子串或 glob 找文件。",
    source_tools.search_code: "按单行字面量搜索。path 可限定单个文件。",
    source_tools.find_symbol: "定位 Python 定义和行号。可限单文件。",
    source_tools.read_file: "读取小文本文件。",
    source_tools.read_lines: "读取带行号的闭区间，从 1 起。",
    source_tools.read_symbol: "读取 Python 定义，方法用类名.方法。",
    source_tools.read_docs: "按 Markdown 标题读取章节。",
    source_tools.find_references: "查 Python 符号的静态引用，动态绑定需补查。",
    source_tools.get_dependencies: "查 Python 符号的直接静态依赖。",
    check_path: "核对相对文件路径及可读性。",
    check_tools.git_status: "现存源码改动和未跟踪文件，不含删除。",
    check_tools.git_diff: "现存跟踪源码相对 HEAD 的差异，可限单文件。",
    check_tools.check_diff: "检查现存跟踪源码差异的空白问题。",
    check_tools.run_tests: "运行指定 tests/test_*.py，可带 ::类::方法。",
    check_tools.run_lint: "Ruff 只检查单个 Python 文件。",
    check_tools.type_check: "mypy 检查单个 Python 文件。",
}
_VERIFY = {"run_tests", "run_lint", "type_check"}
_LIMIT = 4000
_SECRET = re.compile(
    r"(?i)(?:\b[\w-]*?(?:password|passwd|access_token|refresh_token|api[_-]?key|authorization|secret)"
    r"['\"]?\s*[:=]|bearer\s+|sk-[A-Za-z0-9_-]{12})"
)


@cache
def _contracts() -> dict[str, type[BaseModel]]:
    schemas: dict[str, type[BaseModel]] = {}
    for fn in _TOOLS:
        params = inspect.signature(fn).parameters
        fields: dict[str, Any] = {
            key: (
                value.annotation,
                ... if value.default is inspect.Parameter.empty else value.default,
            )
            for key, value in params.items()
            if key != "root"
        }
        schemas[fn.__name__] = create_model(
            fn.__name__,
            __config__=ConfigDict(
                strict=True, extra="forbid", str_max_length=512, hide_input_in_errors=True
            ),
            **fields,
        )
    if schemas.keys() != TOOL_SUBTYPES.keys():
        raise RuntimeError("工具契约与计量不一致")
    return schemas


def tool_specs(can_write: bool) -> list[dict[str, object]]:
    tools = []
    for fn, desc in _TOOLS.items():
        name = fn.__name__
        if not can_write and name in _VERIFY:
            continue
        schema = _contracts()[name].model_json_schema()
        schema.pop("title", None)
        for field in schema["properties"].values():
            field.pop("title", None)
        tools.append(dict(type="function", name=name, description=desc, inputSchema=schema))
    return [
        dict(
            type="namespace",
            name="jobpilot",
            description="项目相对路径用 /。empty 表示无匹配，truncated 表示需缩小读取范围。",
            tools=tools,
        )
    ]


def _validate(name: str, arguments: object, can_write: bool) -> dict[str, Any]:
    if name not in _contracts() or (not can_write and name in _VERIFY):
        raise ToolError("access_denied")
    try:
        return _contracts()[name].model_validate(arguments).model_dump()
    except ValidationError as exc:
        raise ToolError("invalid_arguments") from exc


def _result(
    text: str = "", error: str | None = None, exit_code: int | None = None
) -> dict[str, object]:
    if PRIVATE_KEY.search(text):
        text = "[redacted]"
    safe = "\n".join("[redacted]" if _SECRET.search(line) else line for line in text.split("\n"))
    data: dict[str, object] = {
        "status": "error" if error else "ok" if safe else "empty",
        "text": safe[:_LIMIT],
        "truncated": len(safe) > _LIMIT,
    }
    if error:
        data["error"] = error
    if exit_code is not None:
        data["exit_code"] = exit_code
    return {
        "contentItems": [{"type": "inputText", "text": json.dumps(data, ensure_ascii=False)}],
        "success": error is None,
    }


def _execute(root: Path, can_write: bool, name: str, arguments: object) -> dict[str, object]:
    try:
        values = _validate(name, arguments, can_write)
        fn = next(f for f in _TOOLS if f.__name__ == name)
        with source_scope(), tracing_context(enabled=False):
            tool = StructuredTool.from_function(
                func=partial(fn, root),
                name=name,
                description=_TOOLS[fn],
                args_schema=_contracts()[name],
                infer_schema=False,
            )
            text = tool.invoke(values)
        return _result(text)
    except ToolError as exc:
        return _result(exc.detail, exc.code, exc.exit_code)
    except PermissionError:
        return _result(error="access_denied")
    except (OSError, UnicodeError):
        return _result(error="read_failed")


def run_worker() -> None:
    """独立进程一次只接收一条请求，不从工具入参读取工作区与权限。"""
    root = Path.cwd()
    if len(sys.argv) != 3 or root != Path(sys.argv[1]) or sys.argv[2] not in ("read", "verify"):
        raise ValueError("工具工作区不符")
    payload = json.loads(sys.stdin.buffer.read(16384))
    data = _execute(root, sys.argv[2] == "verify", payload["name"], payload["arguments"])
    sys.stdout.buffer.write(json.dumps(data, ensure_ascii=False).encode())


def call_tool(
    executable: str, root: Path, can_write: bool, name: str, arguments: object
) -> dict[str, object]:
    """仅固定的验证工具需要工作区写权限。命令与沙箱完全由宿主选择。"""
    try:
        args = _validate(name, arguments, can_write)
        verify = name in _VERIFY
        profile = ":workspace" if verify else ":read-only"
        bootstrap = (
            "import sys;sys.path.insert(0," + repr(str(Path(__file__).resolve().parents[2])) + ");"
            "from core.development.agent_tools import run_worker;run_worker()"
        )
        env = {
            k: v
            for k, v in os.environ.items()
            if k.upper()
            in {
                "PATH",
                "PATHEXT",
                "SYSTEMROOT",
                "WINDIR",
                "USERPROFILE",
                "LOCALAPPDATA",
                "APPDATA",
                "TEMP",
                "TMP",
                "SYSTEMDRIVE",
                "COMSPEC",
                "PROGRAMFILES",
                "PROGRAMDATA",
                "HOMEDRIVE",
                "HOMEPATH",
                "CODEX_HOME",
                "HOME",
                "LANG",
                "LC_ALL",
            }
        }
        env.update(JOBPILOT_CODEX_CHILD="1", GIT_OPTIONAL_LOCKS="0", PYTHONDONTWRITEBYTECODE="1")
        proc = subprocess.run(
            [
                executable,
                "sandbox",
                "-C",
                str(root),
                "-P",
                profile,
                "-c",
                "sandbox_workspace_write.network_access=false",
                "--",
                sys.executable,
                "-IB",
                "-X",
                "utf8",
                "-c",
                bootstrap,
                str(root),
                "verify" if verify else "read",
            ],
            input=json.dumps({"name": name, "arguments": args}, ensure_ascii=False).encode(),
            cwd=root,
            env=env,
            timeout=110 if verify else 30,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        reply = json.loads(proc.stdout)
        if not isinstance(reply, dict) or type(reply.get("success")) is not bool:
            return _result(error="internal_error")
        return reply
    except ToolError as exc:
        return _result(error=exc.code)
    except subprocess.TimeoutExpired:
        return _result(error="timeout")
    except (OSError, subprocess.CalledProcessError, ValueError):
        return _result(error="unavailable")
