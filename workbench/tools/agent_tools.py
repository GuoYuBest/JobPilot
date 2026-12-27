"""受信宿主提供固定工具集，只在角色对应或更窄的 Codex 沙箱执行。"""

import inspect
import json
import os
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Callable
from contextlib import nullcontext
from functools import cache, partial
from pathlib import Path
from threading import Event
from time import perf_counter
from typing import Any, TypedDict

from langchain_core.runnables import RunnableLambda
from langchain_core.tools import StructuredTool
from langchain_core.utils.function_calling import convert_to_openai_function
from langsmith import tracing_context
from pydantic import BaseModel, ConfigDict, ValidationError, create_model

from workbench.agents import Role
from workbench.logger import get_request_id, is_request_tracked, log_event
from workbench.logger.tool_names import TOOL_SUBTYPES

from . import (
    check_tools,
    evidence_gate,
    evidence_scope,
    read_worker,
    source_tools,
    symbol_context,
    tool_cache,
)
from .continuation import Pending, current_reads
from .execution_evidence import can_verify_frontend, current_role
from .frontend_check import verify_frontend
from .read_delivery import classify_followups, deliver_read
from .read_pages import capture_pages, truncate_search
from .tool_reply import (
    FRONTEND_STEPS,
    TRUNCATION_MARKER,
    batch_texts,
    decode_reply,
    get_text_limit,
    parse_replies,
)
from .tool_scope import (
    ToolError,
    check_path,
    list_sources,
    normalize_path,
    read_text,
    require_repository,
    source_scope,
)
from .tool_scope import redact_source as redact_source
from .type_cache import select_cache


def search_code(
    root: Path,
    query: str | list[str],
    path: str | list[str] = "",
    context_lines: int = 0,
    symbol: bool = False,
    paired: bool = False,
    whole_word: bool = False,
    auto_read: bool = False,
) -> str:
    """在相同授权范围内选择文本检索或单个 Python 符号的组合检索。"""
    if symbol:
        if not isinstance(query, str) or context_lines != 0 or paired or whole_word or auto_read:
            raise ToolError("invalid_arguments")
        return symbol_context.search_symbol_context(root, query, path)
    text = redact_source(
        source_tools.search_code(root, query, path, context_lines, paired, whole_word, auto_read)
    )
    limit = get_text_limit("search_code")
    if len(text) > limit or text.endswith("… [truncated]"):
        marker = "\n… [truncated]"
        return truncate_search(text, 1, limit - len(marker)) + marker
    return text


_LITERAL_SEARCH = (
    "最多8词并集，path 最多8个文件/目录/glob。paired=true 按等长 query/path 数组逐对搜，"
    "whole_word=true 限完整词。邻行0至5，命中:邻行-。uv.lock 仅查包版本。"
    "单个字符串可用 auto_read=true 展开唯一定义或唯一命中，勿配邻行或 symbol。"
)
# 宿主先按权限过滤。CLI 可能按工具名重新排序，首屏工具由 _SHARED 决定。
_TOOLS: dict[Callable[..., str], str] = {
    source_tools.search_files: "1至8个路径子串或 glob 取并集。",
    search_code: _LITERAL_SEARCH + "或用 symbol=true 仅传单个 Python 标识符及可选范围。",
    source_tools.inspect_code: (
        "搜读1至7项。path 仅限检索，items 优先文件#完整标题、文件:符号或文件:起行-末行，"
        "禁用续读编号。" + _LITERAL_SEARCH
    ),
    source_tools.read_batch: (
        "合并读1至8项。优先文件#完整标题、文件:符号[@行号]、文件:起行-末行，必要时读整文件。"
        '目标行在缺口内才续读，items=["编号"] 或 ["编号:起行-末行"]，'
        "原样用 next_reads[].id，一次一个，限 start 至 end。"
    ),
    check_tools.git_status: "现存源码状态含未跟踪。",
    check_tools.git_diff: "对 HEAD。path 仅单文件字符串，可省。include_status=true 含全局状态。",
    check_tools.check_diff: "现存跟踪源码空白检查。",
    check_tools.run_tests: "1至8个 tests/test_*.py，可带 ::类::方法。",
    check_tools.run_lint: "Ruff 只查1至8个 Python 文件。",
    check_tools.type_check: "mypy 查1至8个 Python 文件。",
    check_tools.verify_python: "全局空白、path 的 Ruff+mypy、tests 的 pytest，失败即停。",
    verify_frontend: "无参数。仅监测台前端全量隔离测试、严格类型、Vite 内存生产构建，失败即停。",
    source_tools.find_symbol: "定位 Python 定义和行号。可限文件或目录。",
    source_tools.find_references: "查 Python 符号的静态引用，动态绑定需补查。",
    check_path: "探测文件或目录可见性。",
    source_tools.read_file: "读取小文本文件。",
    source_tools.read_lines: "读取带行号的闭区间，从 1 起。",
    source_tools.read_symbol: "读取 Python 定义，方法用类名.方法。",
    source_tools.read_docs: "按 Markdown 标题读取章节。",
    source_tools.get_dependencies: "查 Python 符号的直接静态依赖。",
}
_PYTHON_CHECKS = {"run_tests", "run_lint", "type_check", "verify_python"}
_VERIFY = _PYTHON_CHECKS | {"verify_frontend"}
_STOP_ERRORS = frozenset({"timeout", "unavailable", "internal_error"})
_SHARED = {"search_files", "search_code", "inspect_code", "read_batch", "git_status"}
_DIFF = {"git_diff", "check_diff"}
_REVIEW_PAGE_FIELDS = ("page_start", "page_digest")
_ROLES = {
    Role.PROJECT_MANAGER: _SHARED | {"find_symbol"},
    Role.BACKEND_DEVELOPER: _SHARED | _DIFF | _PYTHON_CHECKS | {"find_references"},
    Role.FRONTEND_DEVELOPER: _SHARED | _DIFF | {"check_path", "verify_frontend"},
    Role.TEST_ENGINEER: _SHARED | _DIFF | _VERIFY,
    Role.CODE_REVIEWER: _SHARED | _DIFF | {"find_references"},
}
_VERIFICATION_ROLES = frozenset(
    (Role.BACKEND_DEVELOPER, Role.FRONTEND_DEVELOPER, Role.TEST_ENGINEER)
)
_FORK_ACTIONS = set().union(*_ROLES.values()) - _SHARED - {"verify_frontend"}
_CACHEABLE = {fn.__name__ for fn in _TOOLS if fn.__module__ == source_tools.__name__} | {
    search_code.__name__
}
MAX_READ_BATCH_SIZE = 12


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
            if key != "root" and not (fn is verify_frontend and key == "step")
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


def is_verification(name: str) -> bool:
    return name in _VERIFY


def allows_role_verification(role: Role) -> bool:
    """核对工具协议中的角色限制。角色启动由调用入口单独限制。"""
    return role in _VERIFICATION_ROLES


def allows_frontend_check(can_write: bool, role: Role | None) -> bool:
    return (
        can_write is True
        and role is not None
        and role is current_role()
        and allows_role_verification(role)
        and evidence_scope.current_evidence() is None
        and can_verify_frontend()
        and is_request_tracked(get_request_id())
    )


def _can_register(name: str, can_write: bool, role: Role | None) -> bool:
    if evidence_scope.current_evidence() is not None and (
        role is None or name not in evidence_gate.ALLOWED_TOOLS
    ):
        return False
    if role is not None and name not in _ROLES.get(role, ()):
        return False
    if name == "verify_frontend":
        return allows_frontend_check(can_write, role)
    return not is_verification(name) or (
        can_write and (role is None or allows_role_verification(role))
    )


def _namespace(tools: list[dict[str, object]]) -> list[dict[str, object]]:
    return [
        dict(
            type="namespace",
            name="jobpilot",
            description="相对路径用 /。empty 无匹配，truncated 见 gaps 或 read_batch 续读。",
            tools=tools,
        )
    ]


def _spec(name: str, description: str, *, review_diff_pages: bool = False) -> dict[str, object]:
    schema = _contracts()[name].model_json_schema()
    schema.pop("title", None)
    if name == "git_diff":
        if review_diff_pages:
            description += "单文件差异截断时，可指定 page_start 和 page_digest 逐页读取。"
        else:
            for field in _REVIEW_PAGE_FIELDS:
                schema["properties"].pop(field, None)
    for field in schema["properties"].values():
        field.pop("title", None)
    return dict(type="function", name=name, description=description, inputSchema=schema)


def tool_specs(
    can_write: bool, role: Role | None = None, *, review_diff_pages: bool = False
) -> list[dict[str, object]]:
    """注册本角色、本轮已获授权的工具。"""
    tools = []
    for fn, desc in _TOOLS.items():
        name = fn.__name__
        if not _can_register(name, can_write, role):
            continue
        spec = _spec(name, desc, review_diff_pages=review_diff_pages)
        if role is not None and name not in _SHARED:
            # 保留完整注册契约和单次 RPC。仅延后呈现角色专属定义，不共享权限或回执。
            spec["deferLoading"] = True
        tools.append(spec)
    return _namespace(tools)


class _ForkArguments(TypedDict, total=False):
    path: str | list[str]
    symbol: str
    include_status: bool
    tests: str | list[str]


class _ForkAction(BaseModel):
    model_config = ConfigDict(
        strict=True, extra="forbid", str_max_length=512, hide_input_in_errors=True
    )
    action: str
    args: _ForkArguments


def fork_tool_specs() -> list[dict[str, object]]:
    """父线程无法为不同分支重设动态工具，只注册公共读取和受控动作入口。"""
    tools = [_spec(fn.__name__, desc) for fn, desc in _TOOLS.items() if fn.__name__ in _SHARED]
    tools.append(
        dict(
            type="function",
            name="role_action",
            description="仅限当前角色列明的专属动作。args 使用该动作的参数，无参数时传 {}。",
            inputSchema=convert_to_openai_function(_ForkAction)["parameters"],
        )
    )
    return _namespace(tools)


def resolve_fork_tool(name: object, arguments: object, allowed: set[str]) -> tuple[str, object]:
    """只解包分支授权的动作，不补默认值。实际调用仍走原工具契约及沙箱。"""
    if isinstance(name, str) and name in _SHARED and name in allowed:
        return name, arguments
    if name == "role_action":
        request = _ForkAction.model_validate(arguments)
        if request.action in allowed and request.action in _FORK_ACTIONS:
            return request.action, request.args
    raise ValueError("分支工具未授权")


def fork_tool_hint(role: Role, can_write: bool) -> str:
    """授权来自工具注册表，动作参数按原契约展示。"""
    actions = []
    for fn, desc in _TOOLS.items():
        name = fn.__name__
        if name not in _FORK_ACTIONS or not _can_register(name, can_write, role):
            continue
        fields = _contracts()[name].model_fields
        params = ",".join(
            key if field.is_required() else key + "?"
            for key, field in fields.items()
            if name != "git_diff" or key not in _REVIEW_PAGE_FIELDS
        )
        description = desc if name in _VERIFY | _DIFF else ""
        actions.append(f"{name}({params}){description}")
    example = (
        'action:"find_symbol",args:{symbol:"Run"}'
        if role is Role.PROJECT_MANAGER
        else 'action:"git_diff",args:{include_status:true}'
    )
    return (
        "专属动作只能经 jobpilot 的 role_action 调用，不能直接调用动作名。"
        f"本次允许（? 可省略）{'、'.join(actions)}。"
        f"例如 text(await tools.jobpilot__role_action({{{example}}}))。"
    )


def _validate(name: str, arguments: object, can_write: bool) -> dict[str, Any]:
    if name not in _contracts() or (not can_write and name in _VERIFY):
        raise ToolError("access_denied")
    try:
        values = _contracts()[name].model_validate(arguments).model_dump()
        if any(isinstance(v, list) and not 1 <= len(v) <= 8 for v in values.values()):
            raise ToolError("invalid_arguments")
        if (
            name == "search_code"
            and values["symbol"]
            and (
                not isinstance(values["query"], str)
                or values["context_lines"] != 0
                or values["whole_word"]
            )
        ):
            raise ToolError("invalid_arguments")
        if values.get("paired") and (
            not isinstance(values["query"], list)
            or not isinstance(values["path"], list)
            or len(values["query"]) != len(values["path"])
        ):
            raise ToolError("invalid_arguments")
        if values.get("auto_read") and (
            not isinstance(values["query"], str) or values["context_lines"] or values.get("symbol")
        ):
            raise ToolError("invalid_arguments")
        if name == "inspect_code" and len(values["items"]) > 7:
            raise ToolError("invalid_arguments")
        if name == "git_diff" and values["page_start"] is None and not values["page_digest"]:
            del values["page_start"], values["page_digest"]
        return values
    except ValidationError as exc:
        raise ToolError("invalid_arguments") from exc


def _result(
    text: str = "", error: str | None = None, exit_code: int | None = None, *, name: str = ""
) -> dict[str, object]:
    safe = redact_source(text)
    limit = get_text_limit(name)
    data: dict[str, object] = {
        "status": "error" if error else "ok" if safe else "empty",
        "text": safe[:limit],
        "truncated": len(safe) > limit or bool(TRUNCATION_MARKER.search(safe)),
    }
    if error:
        data["error"] = error
    if exit_code is not None:
        data["exit_code"] = exit_code
    return {
        "contentItems": [
            {
                "type": "inputText",
                "text": json.dumps(data, ensure_ascii=False, separators=(",", ":")),
            }
        ],
        "success": error is None,
    }


def _execute(
    root: Path, can_write: bool, name: str, arguments: object, *, frontend_step: str | None = None
) -> dict[str, object]:
    try:
        values = _validate(name, arguments, can_write)
        fn = next(f for f in _TOOLS if f.__name__ == name)
        bound = partial(fn, root)
        if fn is verify_frontend:
            if frontend_step not in FRONTEND_STEPS:
                raise ToolError("access_denied")
            bound = partial(fn, root, step=frontend_step)
        with tracing_context(enabled=False):
            tool = StructuredTool.from_function(
                func=bound,
                name=name,
                description=_TOOLS[fn],
                args_schema=_contracts()[name],
                infer_schema=False,
            )
            text = tool.invoke(values)
        return _result(text, name=name)
    except ToolError as exc:
        return _result(exc.detail, exc.code, exc.exit_code, name=name)
    except PermissionError:
        return _result(error="access_denied")
    except (OSError, UnicodeError):
        return _result(error="read_failed")


type _Reply = dict[str, object]


def _read_scope(root: Path, name: str, arguments: dict[str, Any]) -> tuple[list[str], set[str]]:
    """依赖清单由当前沙箱重新推导，严禁按上次回执提供的路径读取。"""
    if name in ("read_file", "read_lines", "read_symbol", "read_docs"):
        path = normalize_path(root, arguments["path"])
        return [path], {path}
    if name not in ("read_batch", "inspect_code", "search_code", "find_symbol"):
        return list_sources(root), set()
    selected: set[str] = set()
    if name in ("read_batch", "inspect_code"):
        selected = {source_tools._split_item(root, item)[0] for item in arguments["items"]}
    if name == "read_batch":
        return sorted(selected), selected
    paths = source_tools.search_paths(root, arguments.get("path", ""))
    return sorted(selected.union(paths)), selected


def _run_read(root: Path, job: dict[str, Any]) -> dict[str, Any]:
    name = job["name"]
    arguments = job["arguments"]
    if name not in _CACHEABLE:
        return {"reply": _execute(root, False, name, arguments)}
    files: list[str] | None
    stamp = job.get("stamp")
    try:
        files, selected = _read_scope(root, name, arguments)
        if stamp and tool_cache.unchanged(
            stamp, files, partial(read_text, root), selected=selected
        ):
            return {"reused": True}
    except (ToolError, OSError, UnicodeError):
        if "resume" in job:
            return {"reply": _result("续读范围已失效", "access_denied")}
        # 版本摘要等不适用普通清单，旧指纹也可能无法复核。仍按工具权限执行一次并收集缺口。
        files = None
    with tool_cache.record_reads() as reads, capture_pages() as pages:
        if resume := job.get("resume"):
            if name != "read_batch" or len(arguments["items"]) != 1:
                raise ValueError("续读必须是单项读取")
            try:
                text = source_tools.read_remaining(root, arguments["items"][0], **resume)
                if pages and (pages[0].missing_start, pages[0].missing_end) == (
                    resume["start"],
                    resume["end"],
                ):
                    detail = (
                        "单行过长，无法续读。"
                        if pages[0].reason == "line"
                        else "本次续读未返回源码，请缩小行区间。"
                    )
                    raise ToolError("output_limit", detail + "编号已失效，其他行请按原路径读取。")
                reply = _result(text, name=name)
            except ToolError as exc:
                reply = _result(exc.detail, exc.code, name=name)
            except PermissionError:
                reply = _result(error="access_denied")
            except (OSError, UnicodeError):
                reply = _result(error="read_failed")
        else:
            reply = _execute(root, False, name, arguments)
    result: dict[str, Any] = {"reply": reply}
    if reply["success"] and pages and decode_reply(name, reply).truncated:
        result["pages"] = [page.model_dump() for page in pages]
    if files is None:
        return result
    result["stamp"] = (
        tool_cache.make_stamp(files, reads)
        if reply["success"] and (reads or name == "search_files")
        else None
    )
    if reply["success"]:
        observed = reads.observation(
            manifest_changed=bool(stamp and stamp["manifest"] != tool_cache.manifest_digest(files))
        )
        if counters := observed.model_dump(exclude_defaults=True):
            result["observation"] = counters
    if name == "read_batch" and result["stamp"] and reads.lengths:
        body = decode_reply(name, reply)
        if not body.truncated and "[redacted]" not in body.text:
            result["parts"] = {
                "lengths": reads.lengths,
                "digests": [reads[path] for path in sorted(reads)],
            }
    return result


def must_stop(name: str, reply: _Reply) -> bool:
    """工具不可用、回执损坏或子进程可能被终止，不得交回角色自动重跑。"""
    if reply.get("success") is True:
        return False
    error = decode_reply(name, reply).error
    return error in _STOP_ERRORS or (is_verification(name) and error == "output_limit")


def _run_reads(root: Path, jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Git 操作依赖同一改动清单。独立的源码读取可与 Git 子进程重叠。"""
    groups: dict[bool, list[int]] = {}
    for index, job in enumerate(jobs):
        if is_verification(job["name"]):
            raise ValueError("只读批次不能混入验证")
        uses_git = job["name"] == "git_status" or job["name"] in _DIFF
        groups.setdefault(uses_git, []).append(index)

    stopped = Event()

    def run_group(indices: list[int]) -> dict[int, dict[str, Any]]:
        outcomes: dict[int, dict[str, Any]] = {}
        parsed = source_tools.share_sources() if len(indices) > 1 else nullcontext()
        with check_tools.share_changes(), parsed:
            for i in indices:
                if stopped.is_set():
                    outcomes[i] = {"reply": _result("前项异常，未执行", "internal_error")}
                    continue
                try:
                    outcome = _run_read(root, jobs[i])
                    outcomes[i] = outcome
                    if "reply" in outcome and must_stop(jobs[i]["name"], outcome["reply"]):
                        stopped.set()
                except Exception:
                    stopped.set()
                    raise
        return outcomes

    # 线程会继承当前 ContextVar。先固定可读清单，避免并发初始化或重复查询。
    try:
        list_sources(root)
    except ToolError as exc:
        return [
            {"reply": _result(exc.detail, exc.code, exc.exit_code, name=job["name"])}
            for job in jobs
        ]
    except (OSError, UnicodeError):
        return [{"reply": _result(error="read_failed")} for _ in jobs]
    if len(groups) == 1:
        return list(run_group(next(iter(groups.values()))).values())
    with tracing_context(enabled=False):
        results = RunnableLambda(run_group).batch(
            list(groups.values()), config={"max_concurrency": 2, "callbacks": []}
        )
    ordered = {i: value for group in results for i, value in group.items()}
    return [ordered[i] for i in range(len(jobs))]


def _point_targets(root: Path, jobs: list[dict[str, Any]]) -> frozenset[str] | None:
    """只看本批实参，不信任缓存中的清单。全局差异、预检或搜索必须使用完整清单。"""
    targets: set[str] = set()
    for job in jobs:
        name = job["name"]
        if name not in ("read_batch", "run_tests", "run_lint", "type_check"):
            return None
        try:
            args = _validate(name, job["arguments"], True)
            if name == "read_batch":
                targets.update(_read_scope(root, name, args)[0])
            else:
                paths = args["path"]
                for path in [paths] if isinstance(paths, str) else paths:
                    targets.add(normalize_path(root, path.partition("::")[0]))
        except ToolError:
            # 参数错误交由原流程逐项报告，不丢弃其他合法读取。
            return None
    return frozenset(targets)


def _run_jobs(root: Path, verify: bool, jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not 1 <= len(jobs) <= MAX_READ_BATCH_SIZE:
        raise ValueError("工具批次大小不符")
    with source_scope(selected=_point_targets(root, jobs)):
        if any(job["name"] == "verify_python" for job in jobs):
            if verify or len(jobs) != 1 or jobs[0].get("preflight") is not True:
                raise ValueError("组合验证只能在独立只读沙箱预检")
            # 此分支只跑目标校验和 check_diff，后续步骤由宿主逐个放行。
            return [{"reply": _execute(root, True, "verify_python", jobs[0]["arguments"])}]
        if verify:
            if len(jobs) != 1 or not is_verification(jobs[0]["name"]):
                raise ValueError("验证必须独立执行")
            with select_cache(jobs[0].get("type_cache")):
                job = jobs[0]
                return [
                    {
                        "reply": _execute(
                            root,
                            True,
                            job["name"],
                            job["arguments"],
                            frontend_step=job.get("frontend_step"),
                        )
                    }
                ]
        return _run_reads(root, jobs)


def run_worker() -> None:
    """只读会话逐批重建可读清单，测试与验证仍独立启动。"""
    root = Path.cwd()
    if len(sys.argv) != 3 or root != Path(sys.argv[1]):
        raise ValueError("工具工作区不符")
    if sys.argv[2] == "read-stream":
        with source_tools.share_sources():
            while frame := sys.stdin.buffer.readline(1024 * 1024 + 64):
                if not frame.endswith(b"\n"):
                    raise ValueError("只读请求超限")
                nonce, jobs = json.loads(frame)
                if (
                    not isinstance(nonce, str)
                    or not re.fullmatch("[0-9a-f]{32}", nonce)
                    or not isinstance(jobs, list)
                    or any(job["name"] == "verify_python" for job in jobs)
                ):
                    raise ValueError("只读请求无效")
                result = _run_jobs(root, False, jobs)
                encoded = json.dumps(
                    [nonce, result], ensure_ascii=False, separators=(",", ":")
                ).encode()
                sys.stdout.buffer.write(encoded + b"\n")
                sys.stdout.buffer.flush()
        return
    if sys.argv[2] not in ("read", "verify"):
        raise ValueError("工具工作区不符")
    payload = json.loads(sys.stdin.buffer.read(1024 * 1024))
    data = _run_jobs(root, sys.argv[2] == "verify", payload)
    sys.stdout.buffer.write(json.dumps(data, ensure_ascii=False).encode())


def _sandbox(
    executable: str, root: Path, verify: bool, jobs: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """工作目录、命令和权限由宿主固定。未知结果不拆分重发。"""
    streaming = False
    try:
        command = read_worker.sandbox_command(executable, root, verify)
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
        payload = json.dumps(jobs, ensure_ascii=False).encode()
        raw = None
        if not verify and not any(job["name"] == "verify_python" for job in jobs):
            raw = read_worker.exchange(command, root, env, payload)
            streaming = raw is not None
        if raw is None:
            raw = subprocess.run(
                command,
                input=payload,
                cwd=root,
                env=env,
                timeout=110 if verify else 30,
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            ).stdout
        return parse_replies(raw, jobs, cacheable=_CACHEABLE)
    except subprocess.TimeoutExpired:
        error = "timeout"
    except (OSError, subprocess.CalledProcessError):
        error = "unavailable"
    except ValueError:
        error = "internal_error"
    if streaming:
        read_worker.invalidate()
    return [{"reply": _result(error=error)} for _ in jobs]


def recheck_review_batch(
    executable: str, root: Path, calls: tuple[tuple[str, object], ...]
) -> list[_Reply]:
    """宿主复核不改变模型读取缓存、续读编号或调用次数。"""
    evidence_gate.check_workspace(root)
    if not 1 <= len(calls) <= MAX_READ_BATCH_SIZE or any(
        name not in {"git_status", "git_diff", "read_batch"} for name, _ in calls
    ):
        raise ValueError("审查复核批次无效")
    jobs = [{"name": name, "arguments": _validate(name, args, False)} for name, args in calls]
    start = perf_counter()
    try:
        return [item["reply"] for item in _sandbox(executable, root, False, jobs)]
    finally:
        tool_cache.record_timing("read", (perf_counter() - start) * 1000)


def _check_evidence_tools(
    root: Path, can_write: bool, calls: list[tuple[str, object]]
) -> evidence_gate.ReadGate | None:
    scope = evidence_gate.check_workspace(root)
    if scope is None:
        return None
    role = current_role()
    if role is None or any(not _can_register(name, can_write, role) for name, _ in calls):
        raise ValueError("未获授权的评测工具")
    return evidence_gate.ReadGate(scope, role, _STOP_ERRORS)


def call_read_batch(executable: str, root: Path, calls: list[tuple[str, object]]) -> list[_Reply]:
    """按参数去重。同请求只共享成功读取，命中前由当前只读沙箱检查文件。"""
    if not 1 <= len(calls) <= MAX_READ_BATCH_SIZE:
        raise ValueError("工具批次大小不符")
    gate = _check_evidence_tools(root, False, calls)
    cache = tool_cache.current_cache()
    session = current_reads()
    previous = (
        session.take_prior(root)
        if session
        and any(name in {"read_batch", "inspect_code", "search_code"} for name, _ in calls)
        else []
    )
    jobs: dict[bytes, dict[str, Any]] = {}
    order: list[bytes] = []
    answers: dict[bytes, _Reply] = {}
    prior: dict[bytes, _Reply] = {}
    prior_pages: dict[bytes, list[dict[str, Any]]] = {}
    pending: dict[bytes, Pending] = {}
    selectors: dict[bytes, list[tool_cache.Selector]] = {}
    sample = tool_cache.current_overlap()
    replayed: dict[bytes, list[tool_cache.Part]] = {}
    for i, (name, arguments) in enumerate(calls):
        reason = None
        try:
            values = _validate(name, arguments, False)
            if gate and name == "read_batch" and (reason := gate.first_denial(values["items"])):
                raise ToolError(
                    "invalid_arguments",
                    "只读检索已定位或本次变更的文件、已知符号、行段和项目文档。",
                )
        except ToolError as exc:
            if gate and name == "read_batch":
                if exc.code in _STOP_ERRORS:
                    # 预检阶段尚未启动沙箱。只给故障项原错误码，其余项统一中断。
                    return [
                        _result(error=exc.code if j == i else "internal_error", name=tool)
                        for j, (tool, _) in enumerate(calls)
                    ]
                gate.scope.record_denial(gate.role, reason or "invalid_arguments")
            key = bytes([i])
            order.append(key)
            answers[key] = _result(exc.detail, exc.code, name=name)
            continue
        if name == "read_batch" and any(s.startswith("@more-") for s in values["items"]):
            registry = current_reads()
            try:
                if registry is None or len(values["items"]) != 1:
                    raise ToolError("invalid_arguments", "续读需在原角色内单独传一个编号。")
                request = registry.reserve(root, values["items"][0])
            except ToolError as exc:
                key = bytes([i])
                order.append(key)
                answers[key] = _result(exc.detail, exc.code, name=name)
                if cache is not None:
                    with cache.lock:
                        cache.record({"reply": answers[key]}, 1, False)
                        cache.record_recovery(1, continuation=True, success=False)
                continue
            key = tool_cache.query_key(root, name, values)
            pending[key] = request
            order.append(key)
            jobs[key] = {
                "name": name,
                "arguments": {"items": [request.item]},
                "resume": {
                    "snapshot": request.snapshot,
                    "start": request.start,
                    "end": request.end,
                },
            }
            continue
        identity = source_tools.query_identity(root, name, values)
        key = tool_cache.query_key(root, name, identity)
        order.append(key)
        if key in jobs:
            continue
        job: dict[str, Any] = {"name": name, "arguments": values}
        if cache is not None and name == "read_batch" and isinstance(identity["items"][0], tuple):
            selectors[key] = identity["items"]
        if cache is not None:
            with cache.lock:
                if entry := cache.get(key):
                    job["stamp"], prior[key] = entry
                    prior_pages[key] = cache.pages.get(key, [])
        if cache is not None and key in selectors:
            # 其他批次可能已读取了更新后的同一文件。优先按最新可用版本合成，
            # 同一指纹保留原回执对象；两种路径都要由当前沙箱重新授权和验签。
            candidate = tool_cache.batch_candidate(cache, root, selectors[key])
            if candidate and candidate[0] != job.get("stamp"):
                stamp, parts = candidate
                indexed: list[tool_cache.Part] | None = [] if sample else None
                text = source_tools.replay_batch(selectors[key], parts, indexed=indexed)
                if text is not None:
                    if indexed is not None:
                        replayed[key] = indexed
                    job["stamp"], prior[key] = stamp, _result(text, name=name)
                    prior_pages.pop(key, None)
        jobs[key] = job
    if jobs:
        start = perf_counter()
        try:
            outcomes = _sandbox(executable, root, False, list(jobs.values()))
        finally:
            elapsed_ms = (perf_counter() - start) * 1000
            tool_cache.record_timing("read", elapsed_ms)
        log_event("retrieval.batch", "只读工具批次已执行", elapsed_ms=elapsed_ms)
        counts = Counter(order)
        for key, item in zip(jobs, outcomes, strict=True):
            if item.get("reused") is True:
                answers[key] = prior[key]
                log_event("retrieval.reused", "已核对并复用只读结果")
            else:
                answers[key] = item["reply"]
            name = jobs[key]["name"]
            pages = prior_pages.get(key, []) if item.get("reused") else item.get("pages", [])
            original = answers[key]
            if name in {"read_batch", "inspect_code", "search_code"}:
                answers[key] = deliver_read(
                    root, jobs[key], original, pages, pending.get(key), key, counts[key]
                )
            if cache is not None and name in _CACHEABLE:
                with cache.lock:
                    cache.record(item, counts[key], key in prior)
                    if key in pending:
                        continue
                    if item.get("reused") is True:
                        if sample and key in selectors:
                            ranges = (
                                source_tools.verified_ranges(root, replayed[key])
                                if key in replayed
                                else None
                            )
                            sample.record(
                                key,
                                jobs[key]["stamp"]["content"],
                                ranges,
                                current_role(),
                                counts[key],
                            )
                        if key not in cache or cache[key][0] != jobs[key]["stamp"]:
                            cache.remember(key, jobs[key]["stamp"], original)
                            if pages:
                                cache.pages[key] = pages
                        continue
                    if item.get("stamp") and item["reply"]["success"]:
                        cache.remember(key, item["stamp"], original)
                        if pages:
                            cache.pages[key] = pages
                        if key in selectors and (info := item.get("parts")):
                            body = decode_reply(name, original)
                            texts = batch_texts(body, info["lengths"])
                            indexed = tool_cache.index_batch(selectors[key], texts, info["digests"])
                            cache.batches[key] = root, indexed
                            if sample:
                                sample.record(
                                    key,
                                    item["stamp"]["content"],
                                    source_tools.verified_ranges(root, indexed),
                                    current_role(),
                                    counts[key],
                                )
                    else:
                        cache.pop(key, None)
                        cache.batches.pop(key, None)
                        cache.pages.pop(key, None)
    replies = [answers[key] for key in order]
    if previous and session:
        session.record_followups(classify_followups(root, previous, calls, replies))
    return replies


def call_tool(
    executable: str,
    root: Path,
    can_write: bool,
    name: str,
    arguments: object,
    *,
    guard: Callable[[], None] | None = None,
) -> _Reply:
    if not is_verification(name):
        return call_read_batch(executable, root, [(name, arguments)])[0]
    _check_evidence_tools(root, can_write, [(name, arguments)])
    try:
        values = _validate(name, arguments, can_write)
    except ToolError as exc:
        return _result(exc.detail, exc.code)
    if name == "verify_frontend":
        if (
            guard is None
            or root != Path(__file__).resolve().parents[2]
            or not _can_register(name, can_write, current_role())
        ):
            return _result(error="access_denied")
        return _verify_frontend(executable, root, guard)
    if name == "verify_python":
        if guard is None:
            return _result(error="access_denied")
        return _verify_python(executable, root, values, guard)
    return _run_check(executable, root, name, values)


def _verify_frontend(executable: str, root: Path, guard: Callable[[], None]) -> _Reply:
    """各步使用不同的受限进程。只合并同一版本、完整通过的三份证据。"""
    summaries = []
    source = None
    for step in FRONTEND_STEPS:
        guard()
        if not _can_register("verify_frontend", True, current_role()):
            return _result(error="access_denied")
        job = {"name": "verify_frontend", "arguments": {}, "frontend_step": step}
        reply = _sandbox(executable, root, True, [job])[0]["reply"]
        guard()
        body = decode_reply("verify_frontend", reply, frontend_step=step)
        if body.error:
            reason = "未通过" if body.error == "check_failed" else "未能核实"
            summaries.append(f"{step} {reason}，后续步骤未执行。")
            return _result("\n".join(summaries), body.error, body.exit_code)
        summary, _, digest = body.text.partition("\nsource=")
        if source is not None and source != digest:
            return _result("前端验证期间输入已变化", "internal_error")
        source = digest
        summaries.append(summary)
    return _result("\n".join(summaries))


def _run_check(executable: str, root: Path, name: str, args: dict[str, Any]) -> _Reply:
    job: dict[str, Any] = {"name": name, "arguments": args}
    if name == "verify_python":
        job["preflight"] = True
    start = perf_counter()
    try:
        cache = tool_cache.current_cache() if name == "type_check" else None
        if cache is not None:
            try:
                require_repository(root)
            except (OSError, ToolError):
                cache = None
        with cache.type_cache.use(root) if cache is not None else nullcontext() as identifier:
            if identifier:
                job["type_cache"] = identifier
            reply: _Reply = _sandbox(executable, root, name != "verify_python", [job])[0]["reply"]
            if identifier and cache is not None:
                body = decode_reply(name, reply)
                if body.status == "ok" and not body.truncated:
                    paths = args["path"]
                    paths = [paths] if isinstance(paths, str) else paths
                    expected = dict.fromkeys(normalize_path(root, path) for path in paths)
                    if body.text == f"mypy OK: {', '.join(expected)}":
                        cache.type_cache.confirm()
            return reply
    finally:
        tool_cache.record_timing(name, (perf_counter() - start) * 1000)


def _verify_python(
    executable: str, root: Path, values: dict[str, Any], guard: Callable[[], None]
) -> _Reply:
    completed: list[str] = []
    failure = None
    for name, args in check_tools.split_python_checks(**values):
        guard()
        reply = _run_check(executable, root, name, args)
        body = decode_reply(name, reply)
        if body.status == "error":
            failure = ToolError(body.error or "internal_error", body.text, body.exit_code)
            break
        if not body.text.strip() or body.truncated:
            failure = ToolError("internal_error")
            break
        guard()
        completed.append(body.text)
    try:
        return _result(check_tools.format_python_checks(completed, failure))
    except ToolError as exc:
        return _result(exc.detail, exc.code, exc.exit_code)
