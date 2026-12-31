"""可信桌面宿主在单个临时 App Server 中启动、核对并计量一名原生角色。"""

from __future__ import annotations

import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import tomllib
from collections.abc import Callable
from contextlib import ExitStack, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from hashlib import sha256
from math import ceil
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic, monotonic_ns, sleep
from typing import TYPE_CHECKING, Any, Literal

from backend.config import get_development_settings
from workbench.agents.pilot import PilotDecision
from workbench.agents.pilot_tester import PilotTestReason, pilot_tester_role_args
from workbench.logger import configure_llm_logging
from workbench.logger.command_labels import _unwrap_shell
from workbench.logger.llm_log import PilotNativeStage, log_pilot_native_metrics
from workbench.logger.swe_tools import TOOL_TYPES, ToolReading, ToolStatus
from workbench.logger.swe_usage import TurnMeter
from workbench.models.codex_workspace import (
    CHILD_MARKER,
    build_child_environment,
    read_native_role_definition,
    resolve_codex_cli,
)
from workbench.models.event_stream import READ_SIZE, EventLines
from workbench.models.swe_driver import PILOT_PERMISSION_PROFILE, _pilot_mcp_overrides
from workbench.monitor.backend.json_body import parse_unique_json

from . import pilot_developer as developer
from .confirm_delivery import _git_commit, _resolve_git
from .pilot_design import DESIGN_INSTRUCTIONS, DESIGN_MESSAGE, PilotDesignRun, consume_design_launch
from .pilot_repair import find_pilot_repair_history
from .pilot_review import PilotReviewRun, find_pilot_review, verify_pilot_review_candidate
from .pilot_submissions import (
    get_pilot_owner,
    has_recorded_submission,
    require_pilot_host,
    validate_submission_id,
)
from .pilot_test_checks import PILOT_CHECK_COMMAND, probe_pilot_check_mailbox
from .pilot_tester import (
    PilotTesterRun,
    _read_pilot_test_retry,
    _read_run,
    verify_pilot_tester_candidate,
)
from .task_store import (
    TaskConflictError,
    lock_task_store,
    read_store_snapshot,
    read_task_store,
    table_exists,
)

if TYPE_CHECKING:
    from .agent_settings import RoleId, RoleSettings

_ROOT = Path(__file__).resolve().parents[2]
type _RoleStage = PilotNativeStage | Literal["reviewer", "design"]
type _RoleRun = developer.PilotDeveloperRun | PilotTesterRun | PilotReviewRun | PilotDesignRun
_ROLES: dict[_RoleStage, RoleId] = {
    "manager": "pilot_manager",
    "developer": "pilot_developer",
    "tester": "pilot_tester",
    "design": "pilot_tester",
    "reviewer": "pilot_reviewer",
}
_DESIGN_DESCRIPTION = "仅根据已批准的验收条件独立设计边界或失败场景。"
_READ_ONLY_STAGES = ("manager", "reviewer", "design")
_WORKSPACE_PROFILE = ":workspace"
_LOCAL_ONLY = "sandbox_workspace_write.network_access=false"
_REVIEWER_FILE = _ROOT / "workbench" / "agents" / "pilot-reviewer.toml"
_VERIFIED_ROLE_LAUNCH: ContextVar[tuple[str, _RoleStage, str] | None] = ContextVar(
    "pilot_verified_role_launch", default=None
)
_PREFLIGHT_SECONDS = 20
_SANDBOX_TYPES = {
    ":read-only": "readOnly",
    ":workspace": "workspaceWrite",
    PILOT_PERMISSION_PROFILE: "dangerFullAccess",
}
_THREAD_NOTIFICATIONS = {
    "turn/started",
    "turn/completed",
    "thread/tokenUsage/updated",
    "item/started",
    "item/completed",
}
_NON_TOOLS = {"userMessage", "agentMessage", "reasoning", "plan", "contextCompaction"}
_NATIVE_READING_TYPES = {"imageView", "imageGeneration", "sleep"}
_TOKEN_FIELDS = ("inputTokens", "cachedInputTokens", "outputTokens", "totalTokens")
_MAX_REPORT = 16_384
_SMALL_REVIEW_BYTES = 16 * 1024
_MAX_REVIEW_BYTES = 192 * 1024
_MAX_SEGMENT_BYTES = 2560
_MAX_REVIEW_SEGMENTS = 16
_MAX_LARGE_SEGMENT_BYTES = 8192
_MAX_LARGE_REVIEW_SEGMENTS = 32
_MAX_REVIEW_OUTPUT_TOKENS = 100_000
_REVIEW_SEGMENT_SCRIPT = (
    "import subprocess, sys; "
    "patch = subprocess.run(sys.argv[3:], stdout=subprocess.PIPE, check=True).stdout; "
    "patch = patch.replace(bytes((13, 10)), bytes((10,))); "
    "sys.stdout.buffer.write(patch[int(sys.argv[1]):int(sys.argv[2])])"
)
_POWERSHELL_LOGIN_DIAGNOSTIC = (
    "profile.ps1: Cannot dot-source this command because it was defined "
    "in a different language mode. "
    "To invoke this command without importing its contents, omit the '.' operator.\n"
)
_MAX_TOOLS = 4096
_RUN_LOCK = Lock()
type _Object = dict[str, Any]


class PilotNativeRunError(RuntimeError):
    """协议或结束状态无法核实。原宿主应保留原任务占用并核对现场。"""


class PilotNativeProtocolError(PilotNativeRunError):
    """原生通信中断或协议不完整，不携带原始事件。"""


class PilotNativeStorageError(PilotNativeRunError):
    """启动回调的任务库操作失败，不携带数据库错误正文。"""


def _task_role_settings(task_id: str, stage: _RoleStage) -> tuple[int | None, RoleSettings | None]:
    from .agent_settings import get_task_agent_settings

    snapshot = get_task_agent_settings(task_id)
    if snapshot is None:
        return None, None
    return snapshot.revision, snapshot.for_role(_ROLES[stage])


def _has_overrides(settings: RoleSettings | None) -> bool:
    return settings is not None and settings.effort is not None


def require_unconfigured_native_launch(task_id: str, stage: _RoleStage) -> None:
    """Raw desktop launches cannot apply a frozen role override."""
    if _has_overrides(_task_role_settings(task_id, stage)[1]):
        raise PermissionError("原任务已定制该角色，须由可信原生入口启动并核实配置")


def require_verified_native_launch(task_id: str, stage: _RoleStage, call_id: str) -> None:
    """Configured roles only accept starts signed by the binding runner."""
    if _has_overrides(_task_role_settings(task_id, stage)[1]) and _VERIFIED_ROLE_LAUNCH.get() != (
        task_id,
        stage,
        call_id,
    ):
        raise PermissionError("原任务已定制该角色，须用可信原生入口启动并核实配置")


def verify_pilot_manager_settings(task_id: str, report: str | None) -> None:
    """Bind a configured planning receipt to the exact output from the verified child."""
    if not report or not _has_overrides(_task_role_settings(task_id, "manager")[1]):
        return
    with read_task_store() as db:
        row = None
        if db is not None and table_exists(db, "pilot_manager_settings_receipts"):
            row = db.execute(
                "SELECT digest FROM pilot_manager_settings_receipts WHERE task_id=?",
                (task_id,),
            ).fetchone()
    if row != (sha256(report.strip().encode()).digest(),):
        raise PermissionError("原项目经理已定制，须由可信原生入口核实启动配置及同轮回执")


def _reserve_manager_settings(task_id: str) -> None:
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "CREATE TABLE IF NOT EXISTS pilot_manager_settings_receipts ("
            "task_id TEXT PRIMARY KEY REFERENCES pilot_submissions(task_id), digest BLOB) STRICT"
        )
        if (
            db.execute(
                "INSERT INTO pilot_manager_settings_receipts (task_id) VALUES (?) "
                "ON CONFLICT(task_id) DO NOTHING",
                (task_id,),
            ).rowcount
            != 1
        ):
            raise PilotNativeRunError("已受理定制项目经理，须核对原调用")


def _release_unstarted_manager_settings(task_id: str) -> None:
    with lock_task_store() as db:
        if (
            db.execute(
                "DELETE FROM pilot_manager_settings_receipts WHERE task_id=? AND digest IS NULL",
                (task_id,),
            ).rowcount
            != 1
        ):
            raise PilotNativeRunError("无法核实未启动的定制项目经理占用")


def _confirm_manager_settings(task_id: str, report: str) -> None:
    with lock_task_store() as db, db:
        if (
            db.execute(
                "UPDATE pilot_manager_settings_receipts SET digest=? "
                "WHERE task_id=? AND digest IS NULL",
                (sha256(report.strip().encode()).digest(), task_id),
            ).rowcount
            != 1
        ):
            raise PilotNativeRunError("无法签收定制项目经理回执")


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _write_role_override(
    stage: _RoleStage, settings: RoleSettings | None, directory: Path
) -> tuple[Path, bool]:
    """Render a temporary copy of the role definition, preserving its feature settings."""
    try:
        if stage == "reviewer":
            source = _REVIEWER_FILE
            with source.open("rb") as handle:
                baseline = tomllib.load(handle)
        else:
            source, baseline = read_native_role_definition(_ROLES[stage])
    except (OSError, ValueError):
        raise PilotNativeRunError("无法核实原生角色模板") from None
    fields = baseline.copy()
    features = fields.pop("features", {})
    instructions = fields.get("developer_instructions")
    allowed_fields = {"description", "developer_instructions", "model", "model_reasoning_effort"}
    if (
        not isinstance(instructions, str)
        or fields.keys() - allowed_fields
        or any(not isinstance(value, str) for value in fields.values())
        or not isinstance(features, dict)
        or any(
            not re.fullmatch(r"[a-zA-Z0-9_-]+", key) or type(value) is not bool
            for key, value in features.items()
        )
    ):
        raise PilotNativeRunError("原生角色模板无法安全应用配置")
    if stage == "design":
        if any(features.values()):
            raise PilotNativeRunError("场景设计不允许启用额外工具")
        fields["description"] = _DESIGN_DESCRIPTION
        fields["developer_instructions"] = DESIGN_INSTRUCTIONS
        features.update(shell_tool=False, view_image=False)
    inherits_model = "model" not in fields
    if settings is not None and settings.effort is not None:
        if settings.model is None:
            raise PilotNativeRunError("无法核实保存的原生模型型号")
        if not inherits_model and fields["model"] != settings.model:
            raise PilotNativeRunError("原生角色模型与任务冻结的模型不匹配")
        fields["model_reasoning_effort"] = settings.effort
    lines = [f"{key} = {_toml_string(value)}" for key, value in fields.items()]
    if "features" in baseline or features:
        lines.append("[features]")
        lines.extend(f"{key} = {str(value).lower()}" for key, value in features.items())
        fields["features"] = features
    rendered = "\n".join(lines) + "\n"
    if tomllib.loads(rendered) != fields:
        raise PilotNativeRunError("无法核实临时角色配置")
    target = directory / source.name
    target.write_text(rendered, encoding="utf-8")
    return target, inherits_model


@dataclass(frozen=True, slots=True)
class PilotReviewEvidence:
    """原生调用退出后核实的同候选完整补丁，仅在宿主进程内传递。"""

    run: PilotReviewRun
    patch: str = dataclass_field(repr=False)

    @property
    def output_token_budget(self) -> int:
        # UTF-8 字节数给出保守的补丁 token 上界，另留工具包装余量。
        return min(_MAX_REVIEW_OUTPUT_TOKENS, len(self.patch.encode("utf-8")) + 1024)


def _review_delta(patch: str) -> list[str]:
    # 只忽略未修改的上下文和块标题。保留文件头、增删及末行换行标记。
    return [line for line in patch.split("\n") if not line.startswith((" ", "@@ "))]


def _complete_review_patch(baseline: str, tree: str, context: _Object | None = None) -> str | None:
    args = ("diff", "--no-ext-diff", "--no-textconv")
    try:
        result = _git_commit(*args, baseline, tree, root=_ROOT)
        if result.returncode or result.stderr or not result.stdout.startswith(b"diff --git "):
            return None
        patch = result.stdout.decode("utf-8")
        if len(result.stdout) <= _MAX_REVIEW_BYTES:
            return patch
        if context is None or not patch.endswith("\n") or "\x00" in patch:
            return None
        result = _git_commit(*args, "-U1", baseline, tree, root=_ROOT)
        if result.returncode or result.stderr or not 0 < len(result.stdout) <= _MAX_REVIEW_BYTES:
            return None
        compact = result.stdout.decode("utf-8")
        if not compact.startswith("diff --git ") or _review_delta(patch) != _review_delta(compact):
            return None
        context["immutable_diff_command"] = _immutable_review_diff(baseline, tree, compact=True)
        return compact
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return None


def _immutable_review_diff(baseline: str, tree: str, *, compact: bool = False) -> str:
    executable = _resolve_git(_ROOT).as_posix()
    if os.name == "nt":
        executable = "& '" + executable.replace("'", "''") + "'"
    else:
        executable = shlex.quote(executable)
    return (
        f"{executable} --no-pager --no-replace-objects diff --no-ext-diff --no-textconv "
        f"{'-U1 ' if compact else ''}{baseline} {tree}"
    )


@dataclass(frozen=True, slots=True)
class _ReviewSegments:
    command_template: str
    byte_ranges: tuple[tuple[int, int], ...]
    commands: dict[str, str] = dataclass_field(repr=False)


def _review_segments(command: str, patch: str) -> _ReviewSegments | None:
    """在 Windows 宿主预先固定每条分段读取命令和应返回的完整内容。"""
    patch_bytes = len(patch.encode("utf-8"))
    if not 0 < patch_bytes <= _MAX_REVIEW_BYTES:
        return None
    if patch_bytes > _SMALL_REVIEW_BYTES:
        max_segment_bytes, max_segments = _MAX_LARGE_SEGMENT_BYTES, _MAX_LARGE_REVIEW_SEGMENTS
    else:
        max_segment_bytes, max_segments = _MAX_SEGMENT_BYTES, _MAX_REVIEW_SEGMENTS
    normalized = patch.replace("\r\n", "\n")
    if not normalized.endswith("\n") or any(char in normalized for char in "\r\0\x1b"):
        return None
    bounds = [0]
    offset = 0
    size = 0
    for line in normalized[:-1].split("\n"):
        line_size = len(line.encode("utf-8")) + 1
        if line_size > max_segment_bytes:
            return None
        if size + line_size > max_segment_bytes:
            bounds.append(offset)
            size = 0
        size += line_size
        offset += line_size
    bounds.append(offset)
    if len(bounds) - 1 > max_segments:
        return None
    data = normalized.encode("utf-8")
    # 使用宿主解释器且禁用候选导入。真实只读沙箱支持 Python 的重定向，
    # PowerShell 直接捕获 Git 进程的输出则会被管道权限拦截。
    python = Path(sys.executable).resolve().as_posix().replace("'", "''")
    git_arguments = command.removeprefix("& ")
    template = f"& '{python}' -I -S -c '{_REVIEW_SEGMENT_SCRIPT}' __START__ __END__ {git_arguments}"
    byte_ranges = tuple(zip(bounds[:-1], bounds[1:], strict=True))
    return _ReviewSegments(
        template,
        byte_ranges,
        {
            template.replace(" __START__ __END__ ", f" {start} {end} ", 1): data[start:end].decode(
                "utf-8"
            )
            for start, end in byte_ranges
        },
    )


def preflight_pilot_tester() -> bool:
    """保留只判断信箱可用性的布尔入口。"""
    return probe_pilot_tester() is True


def probe_pilot_tester() -> bool | PilotTestReason:
    """认领前用相同工作区沙箱和固定入口核对信箱读写，不启动模型。"""
    require_pilot_host()
    settings = get_development_settings()
    if not settings.enabled:
        return False
    try:
        executable = resolve_codex_cli(settings)
    except (RuntimeError, OSError):
        return "tool_unavailable"
    try:
        env = build_child_environment()

        def run_probe(name: str, check_id: str) -> bool:
            completed = subprocess.run(
                [
                    executable,
                    "sandbox",
                    "-P",
                    _WORKSPACE_PROFILE,
                    "-C",
                    str(_ROOT),
                    "-c",
                    _LOCAL_ONLY,
                    "--",
                    *PILOT_CHECK_COMMAND,
                    name,
                    check_id,
                ],
                cwd=_ROOT,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=_PREFLIGHT_SECONDS,
                check=False,
            )
            return completed.returncode == 0 and completed.stdout.strip() == b"passed"

        return probe_pilot_check_mailbox(_ROOT, run_probe) or "evidence_unavailable"
    except (subprocess.TimeoutExpired, TimeoutError):
        return "timeout"
    except (BrokenPipeError, ConnectionResetError, EOFError):
        return "stream_interrupted"
    except FileNotFoundError:
        return "tool_unavailable"
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return False


def _obj(value: object) -> _Object:
    return value if isinstance(value, dict) else {}


def _id(value: object) -> str:
    return (
        value if isinstance(value, str) and 0 < len(value) <= 128 and value.strip() == value else ""
    )


def _raw_report(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() and len(value) <= _MAX_REPORT else None


def _review_command_output(item: _Object) -> tuple[str, str] | None:
    if (
        item.get("type") != "commandExecution"
        or item.get("status") != "completed"
        or type(item.get("exitCode")) is not int
        or item["exitCode"] != 0
        or not isinstance(item.get("cwd"), str)
        or Path(item["cwd"]) != _ROOT
        or not isinstance(item.get("command"), str)
        or len(item["command"]) > 4096
        or not isinstance(item.get("aggregatedOutput"), str)
    ):
        return None
    try:
        _, body = _unwrap_shell(item["command"].strip())
    except ValueError:
        return None
    command = re.sub(r"[ \t]+", " ", body.strip(" \t"))
    output: str = item["aggregatedOutput"].replace("\r\n", "\n")
    return command, output.removeprefix(_POWERSHELL_LOGIN_DIAGNOSTIC)


class _ChildTurn:
    def __init__(self, turn_id: str, root_turn: str, when_ns: int) -> None:
        self.turn_id = turn_id
        self.root_turn = root_turn
        self.start_ns = when_ns
        self.end_ns: int | None = None
        self.status: str | None = None
        self.meter = TurnMeter()
        self.has_usage = False
        self.valid_tools = True
        self.tools: dict[str, str] = {}
        self.tool_outcomes: dict[str, ToolStatus] = {}
        self.final: tuple[str, str] | None = None

    def observe(self, method: str, params: _Object, when_ns: int, *, bound: bool) -> None:
        if method == "turn/completed":
            turn = _obj(params.get("turn"))
            if (
                self.end_ns is not None
                or turn.get("id") != self.turn_id
                or turn.get("rootTurnId") not in (None, self.root_turn, self.turn_id)
                or turn.get("status") not in ("completed", "failed", "interrupted")
            ):
                raise PilotNativeRunError("原生子角色结束轮次不符")
            self.status, self.end_ns = turn["status"], when_ns
            return
        if params.get("turnId") != self.turn_id or self.end_ns is not None:
            raise PilotNativeRunError("原生子角色计量轮次不符")
        if method == "thread/tokenUsage/updated":
            if len(self.meter.samples) >= _MAX_TOOLS:
                raise PilotNativeRunError("原生子角色用量记录超出上限")
            total = _obj(_obj(params.get("tokenUsage")).get("total"))
            if not all(
                type(total.get(field)) is int and 0 <= total[field] < 2**53
                for field in _TOKEN_FIELDS
            ):
                self.meter.is_valid = False
                return
            self.meter.observe(
                method, {"tokenUsage": {"total": {k: total[k] for k in _TOKEN_FIELDS}}}
            )
            self.has_usage = True
            return
        item = _obj(params.get("item"))
        kind = item.get("type")
        key = _id(item.get("id"))
        if (
            kind == "agentMessage"
            and item.get("phase") == "final_answer"
            and method == "item/completed"
        ):
            # Only a bound child can supply final text. No item or tool bodies enter the meter.
            if bound and key and (report := _raw_report(item.get("text"))) is not None:
                if self.final and self.final != (key, report):
                    raise PilotNativeRunError("发现多个原生子角色最终回执")
                self.final = key, report
        if isinstance(kind, str) and kind in _NON_TOOLS:
            return
        if kind in ("collabAgentToolCall", "subAgentActivity"):
            raise PilotNativeRunError("原生子角色尝试再次委派")
        if (
            not isinstance(kind, str)
            or kind not in TOOL_TYPES.keys() | _NATIVE_READING_TYPES
            or not key
        ):
            self.valid_tools = False
            return
        if len(self.tools) >= _MAX_TOOLS and key not in self.tools:
            raise PilotNativeRunError("原生子角色工具计量超出上限")
        if self.tools.setdefault(key, kind) != kind:
            self.valid_tools = False
            self.tool_outcomes[key] = "unknown"
            return
        if method == "item/completed":
            outcome: ToolStatus = "unknown"
            if kind in TOOL_TYPES:
                status = item.get("status")
                clean = {
                    "type": kind,
                    "status": status if isinstance(status, str) else None,
                    "exitCode": item.get("exitCode") if type(item.get("exitCode")) is int else None,
                    "success": item.get("success") if type(item.get("success")) is bool else None,
                    "error": item.get("error") is not None or None,
                }
                reading = ToolReading.from_item(clean)
                reading.complete(clean, None)
                outcome = reading.status
            if self.tool_outcomes.setdefault(key, outcome) != outcome:
                self.tool_outcomes[key] = "unknown"

    def metrics(self, *, clean_finish: bool) -> dict[str, object]:
        data: dict[str, object] = {}
        if self.has_usage and self.meter.is_valid:
            for field in ("input_tokens", "cached_input_tokens", "output_tokens"):
                data[field] = sum(getattr(sample, field) for sample in self.meter.samples)
        if self.end_ns is not None:
            data["elapsed_ms"] = (self.end_ns - self.start_ns) // 1_000_000
        has_known_outcomes = (
            self.valid_tools
            and self.tool_outcomes.keys() == self.tools.keys()
            and all(
                status in ("completed", "failed", "declined")
                for status in self.tool_outcomes.values()
            )
        )
        if self.tools or (clean_finish and self.status == "completed" and self.valid_tools):
            data["tool_count"] = len(self.tools)
            failed_tools = sum(status == "failed" for status in self.tool_outcomes.values())
            if failed_tools or has_known_outcomes:
                data["failed_tool_count"] = failed_tools
        data["native_complete"] = (
            clean_finish
            and self.status == "completed"
            and has_known_outcomes
            and "input_tokens" in data
        )
        return data


class _Session:
    def __init__(
        self,
        stage: _RoleStage,
        profile: str,
        message: str,
        on_started: Callable[[], None],
        *,
        review_command: str | None = None,
        review_patch: str | None = None,
        recovery_segments: dict[str, str] | None = None,
        allow_review_prefix: bool = False,
        expected_model: str | None = None,
        expected_effort: str | None = None,
    ) -> None:
        self.role = _ROLES[stage]
        self.is_design = stage == "design"
        self.profile, self.message, self.on_started = profile, message, on_started
        self.outgoing = bytearray()
        self.pending: set[int] = set()
        self.root = self.root_turn = self.child = ""
        self.root_done = False
        self.bound = False
        self.turn: _ChildTurn | None = None
        self.spawn_id = ""
        self.waited_report: tuple[str, str] | None = None
        self.error: Exception | None = None
        self.expected_model = expected_model
        self.expected_effort = expected_effort
        self.expected_role_file: Path | None = None
        self.expected_parent_model: str | None = None
        self.review_command = review_command
        self.review_patch = review_patch
        self.review_output_incomplete = False
        self.review_output_complete = False
        self.recovery_segments = recovery_segments or {}
        self.recovery_segments_seen: set[str] = set()
        self.allow_review_prefix = allow_review_prefix
        self.lines = EventLines(self.receive)
        self.send(
            "initialize",
            {
                "clientInfo": {"name": "jobpilot", "version": "1"},
                "capabilities": {"experimentalApi": True},
            },
            1,
        )

    def send(self, method: str, params: _Object | None = None, rpc_id: int | None = None) -> None:
        entry: _Object = {"method": method}
        if params is not None:
            entry["params"] = params
        if rpc_id is not None:
            entry["id"] = rpc_id
            self.pending.add(rpc_id)
        self.outgoing.extend(json.dumps(entry, ensure_ascii=False).encode() + b"\n")

    def receive(self, line: bytes) -> None:
        if self.error is not None:
            return
        try:
            message = _obj(json.loads(line))
            method = message.get("method")
            if "id" in message:
                rpc_id = message["id"]
                if (
                    "method" in message
                    or type(rpc_id) is not int
                    or rpc_id not in self.pending
                    or "error" in message
                    or not isinstance(message.get("result"), dict)
                ):
                    raise PilotNativeProtocolError("原生运行出现未知应答、审批或宿主工具请求")
                self.pending.remove(rpc_id)
                self.response(rpc_id, message["result"])
            elif isinstance(method, str):
                self.notify(method, _obj(message.get("params")), monotonic_ns())
            else:
                raise PilotNativeProtocolError("原生协议缺少消息类型")
        except PilotNativeRunError as error:
            self.error = error
        except sqlite3.Error:
            self.error = PilotNativeStorageError("原生启动回调无法核实任务库记录")
        except (
            json.JSONDecodeError,
            UnicodeDecodeError,
            RecursionError,
            ConnectionError,
            EOFError,
        ):
            self.error = PilotNativeProtocolError("原生协议消息无法读取")
        except Exception:
            self.error = PilotNativeRunError("无法处理原生协议或启动回调")

    def response(self, rpc_id: int, result: _Object) -> None:
        if rpc_id == 1:
            self.send("initialized")
            self.send("config/read", {"cwd": str(_ROOT), "includeLayers": False}, 2)
        elif rpc_id == 2:
            cfg = result.get("config")
            servers = _obj(cfg).get("mcp_servers", {})
            if (
                not isinstance(cfg, dict)
                or not isinstance(servers, dict)
                or any(_obj(server).get("enabled") is not False for server in servers.values())
            ):
                raise PilotNativeRunError("无法确认已停用原生会话的 MCP 服务")
            if self.expected_role_file is not None:
                registrations = _obj(cfg.get("agents"))
                role_file = _obj(registrations.get(self.role)).get("config_file")
                if not isinstance(role_file, str) or Path(role_file) != self.expected_role_file:
                    raise PilotNativeRunError("原生会话没有注册已冻结的角色配置")
            if self.is_design and _obj(cfg.get("features")).get("shell_tool") is not False:
                raise PilotNativeRunError("无法核实场景设计已禁用 Shell")
            self.send(
                "thread/start",
                {
                    "cwd": str(_ROOT),
                    "approvalPolicy": "never",
                    "permissions": self.profile,
                    "ephemeral": True,
                },
                3,
            )
        elif rpc_id == 3:
            thread = _obj(result.get("thread"))
            sandbox = _obj(result.get("sandbox"))
            root = _id(thread.get("id"))
            cwd, roots = result.get("cwd"), result.get("runtimeWorkspaceRoots")
            if (
                not root
                or self.root not in ("", root)
                or thread.get("ephemeral") is not True
                or thread.get("path") is not None
                or result.get("approvalPolicy") != "never"
                or _obj(result.get("activePermissionProfile")).get("id") != self.profile
                or not isinstance(cwd, str)
                or Path(cwd) != _ROOT
                or not isinstance(roots, list)
                or len(roots) != 1
                or not isinstance(roots[0], str)
                or Path(roots[0]) != _ROOT
                or sandbox.get("type") != _SANDBOX_TYPES[self.profile]
                or sandbox.get("networkAccess", False) is not False
                or sandbox.get("writableRoots")
            ):
                raise PilotNativeRunError("无法确认原生临时根会话或权限配置")
            if self.expected_parent_model is not None and result.get("model") != (
                self.expected_parent_model
            ):
                raise PilotNativeRunError("原生会话继承的模型与任务冻结的模型不匹配")
            self.root = root
            self.send(
                "turn/start",
                {
                    "threadId": root,
                    "input": [{"type": "text", "text": self.message, "text_elements": []}],
                },
                4,
            )
        elif rpc_id == 4:
            turn = _id(_obj(result.get("turn")).get("id"))
            if not turn or self.root_turn not in ("", turn):
                raise PilotNativeRunError("根会话轮次不符")
            self.root_turn = turn
        else:
            thread = _obj(result.get("thread"))
            origin = _obj(_obj(_obj(thread.get("source")).get("subAgent")).get("thread_spawn"))
            if (
                thread.get("id") != self.child
                or thread.get("parentThreadId") != self.root
                or thread.get("agentRole") != self.role
                or thread.get("path") is not None
                or origin.get("parent_thread_id") != self.root
                or origin.get("agent_role") != self.role
            ):
                raise PilotNativeRunError("原生子角色的实际角色或父线程不匹配")
            if (
                self.expected_model is not None
                and thread.get("model") != self.expected_model
                or self.expected_effort is not None
                and thread.get("reasoningEffort") != self.expected_effort
            ):
                raise PilotNativeRunError("无法核实原生子角色应用了冻结的模型和推理强度")
            self.bound = True
            self.on_started()

    def child_id(self, key: object) -> None:
        if not (found := _id(key)) or found == self.root or self.child not in ("", found):
            raise PilotNativeRunError("原生运行出现额外或无效子线程")
        self.child = found

    def notify(self, method: str, params: _Object, when_ns: int) -> None:
        if method == "thread/started":
            thread = _obj(params.get("thread"))
            key = _id(thread.get("id"))
            if not self.root and 3 in self.pending and not thread.get("parentThreadId") and key:
                self.root = key
            elif key != self.root:
                self.child_id(key)
            return
        if method == "model/rerouted" or (
            method == "error" and params.get("willRetry") is not True
        ):
            raise PilotNativeRunError("原生运行发生改派或执行错误")
        if method not in _THREAD_NOTIFICATIONS:
            # Notifications often carry only a projection or a text delta. Never retain it.
            announced = params.get("threadId")
            if announced is not None and announced != self.root and self.root_turn:
                self.child_id(announced)
            return
        key = _id(params.get("threadId"))
        if not key or not self.root:
            raise PilotNativeRunError("原生协议通知没有线程归属")
        if key == self.root:
            self.observe_root(method, params)
            return
        self.child_id(key)
        if method == "turn/started":
            turn = _obj(params.get("turn"))
            turn_id = _id(turn.get("id"))
            if (
                self.turn
                or not self.root_turn
                or not turn_id
                or turn_id == self.root_turn
                or turn.get("rootTurnId") not in (None, self.root_turn, turn_id)
            ):
                raise PilotNativeRunError("原生子角色启动轮次不符")
            self.turn = _ChildTurn(turn_id, self.root_turn, when_ns)
            self.send("thread/read", {"threadId": key, "includeTurns": False}, 5)
        elif self.turn is not None:
            self.turn.observe(method, params, when_ns, bound=self.bound)
            if self.is_design and (self.turn.tools or not self.turn.valid_tools):
                raise PilotNativeRunError("场景设计角色不得调用工具")
            if self.review_command and method == "item/completed":
                self.observe_review_output(_obj(params.get("item")))
        else:
            raise PilotNativeRunError("原生子角色计量早于轮次启动")

    def observe_review_output(self, item: _Object) -> None:
        if not self.bound or not self.review_command or self.review_patch is None:
            return
        observed = _review_command_output(item)
        if observed is None:
            return
        command, output = observed
        if command == self.review_command:
            expected = self.review_patch.replace("\r\n", "\n")
            self.review_output_complete |= output == expected
            self.review_output_incomplete |= (
                output != expected
                and output.startswith("diff --git ")
                and expected.startswith(output)
            )
        elif self.has_review_aggregate and self.recovery_segments.get(command) == output:
            self.recovery_segments_seen.add(command)

    @property
    def has_review_aggregate(self) -> bool:
        return self.review_output_complete or (
            self.allow_review_prefix
            and bool(self.recovery_segments)
            and self.review_output_incomplete
        )

    def observe_root(self, method: str, params: _Object) -> None:
        if method in ("turn/started", "turn/completed"):
            turn = _obj(params.get("turn"))
            turn_id = _id(turn.get("id"))
            if not turn_id or self.root_turn not in ("", turn_id) or self.root_done:
                raise PilotNativeRunError("根会话轮次不符")
            self.root_turn = turn_id
            if method == "turn/completed":
                if turn.get("status") != "completed":
                    raise PilotNativeRunError("协调会话未正常结束")
                self.root_done = True
            return
        if params.get("turnId") != self.root_turn or not self.root_turn:
            raise PilotNativeRunError("协调会话通知轮次不符")
        if method == "thread/tokenUsage/updated":
            return
        item = _obj(params.get("item"))
        kind = item.get("type")
        if isinstance(kind, str) and kind in _NON_TOOLS:
            return
        if kind == "subAgentActivity" and item.get("kind") in ("started", "completed"):
            self.child_id(item.get("agentThreadId"))
            return
        if kind == "collabAgentToolCall" and item.get("senderThreadId") == self.root:
            tool, targets = item.get("tool"), item.get("receiverThreadIds")
            if tool in ("spawnAgent", "wait") and isinstance(targets, list) and len(targets) <= 1:
                if targets:
                    self.child_id(targets[0])
                if tool == "spawnAgent":
                    key = _id(item.get("id"))
                    if not key or self.spawn_id not in ("", key):
                        raise PilotNativeRunError("协调会话再次请求启动子角色")
                    self.spawn_id = key
                elif method == "item/completed" and targets and item.get("status") == "completed":
                    states = _obj(item.get("agentsStates"))
                    if states.keys() - {self.child}:
                        raise PilotNativeRunError("协调会话等待回执包含额外子线程")
                    state = _obj(states.get(self.child))
                    if state.get("status") == "completed" and (
                        report := _raw_report(state.get("message"))
                    ):
                        candidate = self.child, report
                        if self.waited_report not in (None, candidate):
                            raise PilotNativeRunError("同一子线程等待回执不一致")
                        self.waited_report = candidate
                return
        raise PilotNativeRunError("协调会话使用了委派和等待之外的工具")

    @property
    def done(self) -> bool:
        return bool(
            self.root_done
            and self.bound
            and self.turn
            and self.turn.end_ns is not None
            and not self.pending
        )

    def report(self) -> str:
        if not self.done or not self.turn or self.turn.status != "completed":
            raise PilotNativeRunError("未核实原生子角色完成")
        if self.turn.final is not None:
            report = self.turn.final[1]
        elif self.waited_report is not None and self.waited_report[0] == self.child:
            report = self.waited_report[1]
        else:
            raise PilotNativeRunError("未获得匹配子角色的实际最终回执")
        if self.review_command and (
            not self.has_review_aggregate
            or self.recovery_segments_seen != self.recovery_segments.keys()
        ):
            try:
                blocked = _obj(parse_unique_json(report)).get("status") == "blocked"
            except (ValueError, RecursionError):
                blocked = False
            if not blocked:
                raise PilotNativeRunError("未核实只读审查角色读取原候选的 Git 差异")
        return report


def _exchange(child: subprocess.Popen[bytes], session: _Session, timeout_seconds: float) -> None:
    source, target = child.stdout, child.stdin
    if source is None or target is None:
        raise PilotNativeProtocolError("原生进程缺少执行管道")
    os.set_blocking(source.fileno(), False)
    os.set_blocking(target.fileno(), False)
    deadline = monotonic() + timeout_seconds
    while True:
        if monotonic() >= deadline:
            raise PilotNativeRunError("原生进程超过时限，角色结果待核实")
        chunk = source.read(READ_SIZE)
        if chunk:
            session.lines.feed(chunk)
        elif chunk == b"" or child.poll() is not None:
            session.lines.finish()
            if session.error is not None:
                raise session.error
            if session.lines.has_dropped_lines:
                raise PilotNativeProtocolError("原生协议存在缺失事件")
            if child.wait(timeout=max(0.01, deadline - monotonic())) != 0 or not session.done:
                raise PilotNativeRunError("原生进程提前关闭或非正常退出")
            return
        if session.error is not None:
            raise session.error
        if session.lines.has_dropped_lines:
            raise PilotNativeProtocolError("原生协议存在缺失事件")
        if session.done and not target.closed:
            target.close()
        if session.outgoing:
            written = target.write(session.outgoing)
            if written:
                del session.outgoing[:written]
        if not chunk:
            sleep(0.01)


def _native_round(run: developer.PilotDeveloperRun | PilotTesterRun | None) -> int | None:
    """回查已绑定的轮次。只有旧版历史查询兼容缺少首次交接记录的情况。"""
    if run is None:
        return 0
    task = run.task_id
    with read_store_snapshot() as db:
        if (
            db is not None
            and table_exists(db, "pilot_developer_runs")
            and db.execute("SELECT 1 FROM pilot_developer_runs WHERE task_id=?", (task,)).fetchone()
        ):
            return _native_binding(db, run).get("native_round")
    call = run.developer_call_id if isinstance(run, PilotTesterRun) else run.call_id
    history = find_pilot_repair_history(task_id=task)
    legacy_initial = 0 if history and isinstance(run, developer.PilotDeveloperRun) else None
    return next((r.round_number for r in history if r.repair_call_id == call), legacy_initial)


def _native_binding(
    db: sqlite3.Connection, run: developer.PilotDeveloperRun | PilotTesterRun
) -> dict[str, int]:
    """在同一只读快照内查明轮次、补测和续测，不将调用编号传入日志。"""
    from .pilot_codex import count_codex_repairs, is_codex_candidate
    from .pilot_coverage import coverage_origin

    task = run.task_id
    call = run.developer_call_id if isinstance(run, PilotTesterRun) else run.call_id
    origin = coverage_origin(db, task, call)
    if origin is None:
        return {}
    source, revision = origin
    if is_codex_candidate(db, task):
        if (
            not isinstance(run, PilotTesterRun)
            or not db.execute(
                "SELECT 1 FROM pilot_codex_candidates WHERE task_id=? AND call_id=?",
                (task, source),
            ).fetchone()
        ):
            return {}
        number = count_codex_repairs(db, task, source)
    elif (
        table_exists(db, "pilot_developer_handoffs")
        and db.execute(
            "SELECT 1 FROM pilot_developer_handoffs WHERE task_id=? AND call_id=?",
            (task, source),
        ).fetchone()
    ):
        number = 0
    elif table_exists(db, "pilot_repair_runs") and (
        repair := db.execute(
            "SELECT round_number FROM pilot_repair_runs "
            "WHERE task_id=? AND repair_call_id=? AND state='claimed'",
            (task, source),
        ).fetchone()
    ):
        number = repair[0]
    else:
        return {}
    fields = {"native_round": number, "native_revision": revision}
    if isinstance(run, PilotTesterRun):
        if not (test := _read_run(db, task)) or test.run != run:
            return {}
        try:
            retry = _read_pilot_test_retry(db, run)
        except (TaskConflictError, ValueError):
            return {}
        if (
            retry is None
            and table_exists(db, "pilot_test_retries")
            and db.execute(
                "SELECT 1 FROM pilot_test_retries WHERE task_id=? AND developer_call_id=?",
                (task, call),
            ).fetchone()
        ):
            # 同候选有续测记录却未匹配当前调用，不能冒认初测。
            return {}
        fields["native_attempt"] = int(retry is not None)
    return fields


def _meter_fields(run: _RoleRun | None) -> dict[str, int]:
    if run is None:
        return {"native_round": 0}
    if isinstance(run, (PilotReviewRun, PilotDesignRun)):
        return {}
    with read_store_snapshot() as db:
        return _native_binding(db, run) if db is not None else {}


def _approved_context(
    task_id: str,
    stage: _RoleStage,
    run: _RoleRun | None,
    dispatch: PilotDecision | None,
) -> _Object:
    if (
        stage == "design"
        and dispatch is None
        and isinstance(run, PilotDesignRun)
        and run.task_id == task_id
    ):
        return consume_design_launch(run)
    if (
        stage == "developer"
        and dispatch is None
        and isinstance(run, developer.PilotDeveloperRun)
        and run.task_id == task_id
    ):
        paths = developer.verify_pilot_developer_launch(run=run, authorized=True)
        return run.model_dump() | {"allowed_paths": list(paths)}
    owner = get_pilot_owner()
    with read_task_store() as db:
        if db is None or not has_recorded_submission(db, task_id, owner):
            raise PermissionError("无法核实原工作台提交或宿主")
        if stage == "manager" and run is None and isinstance(dispatch, PilotDecision):
            if dispatch.task_id == task_id and dispatch.action == "plan":
                return {"task_id": task_id}
        elif (
            stage == "tester"
            and dispatch is None
            and isinstance(run, PilotTesterRun)
            and run.task_id == task_id
        ):
            verify_pilot_tester_candidate(run, owner=owner, state="claimed")
            return run.model_dump()
        elif (
            stage == "reviewer"
            and dispatch is None
            and isinstance(run, PilotReviewRun)
            and run.task_id == task_id
        ):
            baseline, reviewed_paths = verify_pilot_review_candidate(run, state="claimed")
            path = _REVIEWER_FILE.relative_to(_ROOT).as_posix()
            try:
                source = _git_commit("show", f"{baseline}:{path}", root=_ROOT)
                if source.returncode or _REVIEWER_FILE.resolve(strict=True) != _REVIEWER_FILE:
                    raise OSError
                current = tomllib.loads(_REVIEWER_FILE.read_text("utf-8"))
                original = tomllib.loads(source.stdout.decode("utf-8"))
            except (OSError, ValueError, subprocess.SubprocessError):
                raise PilotNativeRunError("无法核实基线的只读审查角色配置") from None
            if current != original:
                raise PilotNativeRunError("候选包含未生效的只读审查角色配置")
            from .pilot_pages import review_page_context

            return run.model_dump() | {
                **review_page_context(run),
                "baseline_commit": baseline,
                "changed_paths": reviewed_paths,
                "immutable_diff_command": _immutable_review_diff(baseline, run.candidate_tree),
            }
    raise PermissionError("缺少本轮同号的原生角色派发或认领凭据")


def run_pilot_native_role(
    task_id: str,
    *,
    stage: _RoleStage,
    message: str,
    authorized: bool,
    on_started: Callable[[], None],
    run: _RoleRun | None = None,
    dispatch: PilotDecision | None = None,
    permission_profile: Literal[":danger-full-access"] | None = None,
    full_access_authorized: bool = False,
    timeout_seconds: float = 600,
    on_truncated_review: Callable[[PilotReviewEvidence], None] | None = None,
    review_recovery: PilotReviewEvidence | None = None,
) -> str:
    """原宿主同步发起一次调用，成功返回已核对来源的原始角色回执。"""
    require_pilot_host()
    validate_submission_id(task_id)
    if (
        authorized is not True
        or stage not in _ROLES
        or (
            stage == "design" and (message != DESIGN_MESSAGE or full_access_authorized is not False)
        )
        or (
            stage != "reviewer" and (on_truncated_review is not None or review_recovery is not None)
        )
        or (on_truncated_review is not None and not callable(on_truncated_review))
        or (
            permission_profile is not None
            and (
                permission_profile != PILOT_PERMISSION_PROFILE
                or stage in _READ_ONLY_STAGES
                or full_access_authorized is not True
            )
        )
        or not callable(on_started)
        or not isinstance(message, str)
        or not message.strip()
        or len(message) > 32_768
        or type(timeout_seconds) not in (int, float)
        or not 0 < timeout_seconds <= 3600
    ):
        raise ValueError("原生角色调用缺少有效授权或参数")
    if not _RUN_LOCK.acquire(blocking=False):
        raise PilotNativeRunError("本宿主已有原生运行待完成")
    try:
        context = _approved_context(task_id, stage, run, dispatch)
        revision, role_settings = _task_role_settings(task_id, stage)
        configured = _has_overrides(role_settings)
        if (
            role_settings is not None
            and role_settings.model is not None
            and role_settings.effort is not None
        ):
            from workbench.models.codex_catalog import require_agent_effort

            try:
                require_agent_effort(_ROLES[stage], role_settings.model, role_settings.effort)
            except ValueError as error:
                raise PilotNativeRunError(str(error)) from None
        settings = get_development_settings()
        if not settings.enabled:
            raise PermissionError("工作台开发调用未启用")
        if stage == "developer":
            developer.require_pilot_write_access(settings)
        binding = _meter_fields(run)
        configure_llm_logging(settings.logging)
        executable = resolve_codex_cli(settings)
        profile = permission_profile or (
            ":read-only" if stage in _READ_ONLY_STAGES else _WORKSPACE_PROFILE
        )
        patch = None
        segments = None
        is_large_review = False
        recovery_note = ""
        if isinstance(run, PilotReviewRun):
            patch = _complete_review_patch(context["baseline_commit"], run.candidate_tree, context)
            is_large_review = patch is not None and len(patch.encode("utf-8")) > _SMALL_REVIEW_BYTES
            if (
                patch is not None
                and os.name == "nt"
                and (
                    is_large_review
                    or on_truncated_review is not None
                    or review_recovery is not None
                )
            ):
                segments = _review_segments(context["immutable_diff_command"], patch)
            if review_recovery is not None:
                claim = find_pilot_review(run.task_id, call_id=run.call_id)
                if (
                    patch is None
                    or segments is None
                    or patch != review_recovery.patch
                    or claim is None
                    or claim.retry_of != review_recovery.run.call_id
                    or run.model_copy(update={"call_id": review_recovery.run.call_id})
                    != review_recovery.run
                    or run.call_id == review_recovery.run.call_id
                ):
                    raise PilotNativeRunError("续审完整取证与原候选不一致")
            if patch is None or (is_large_review and segments is None):
                patch = None
                context["review_evidence_unavailable"] = True
            elif is_large_review and segments is not None:
                context["review_diff_segments"] = {
                    "command_template": segments.command_template,
                    "byte_ranges": segments.byte_ranges,
                }
                recovery_note = (
                    "\n大型候选的只读取证。先原样单独运行 immutable_diff_command。"
                    "固定命令须成功。若只显示前段，继续按下述固定分段补齐完整证据。"
                    "依次将 review_diff_segments.command_template 中的 __START__ __END__ "
                    "替换为 byte_ranges 的一对十进制字节边界，以单个空格分隔，其余字符保持原样。"
                    "逐条单独执行全部分段。"
                    "工具支持时每条使用 max_output_tokens=12000 和 login=false。"
                    "同一轮已完整读到的分段无需重读，只补齐仍缺失或截断的分段。"
                    "新角色须重新从 Git 覆盖全部分段，不沿用其他角色读过的序号。"
                    "这些命令只读相同 Git 树的固定字节区间，不运行候选代码。"
                    "任一分段无法完整读取时按实际原因返回 blocked。"
                )
            elif review_recovery is not None and segments is not None:
                context["recovery_read_commands"] = list(segments.commands)
                recovery_note = (
                    "\n同候选续审的只读取证顺序。先原样单独运行 immutable_diff_command。"
                    "随后逐条单独执行 recovery_read_commands 中的所有宿主固定分段读取命令。"
                    "这些命令只用隔离解释器的标准库读取相同 Git 树的固定字节区间，不运行候选代码。"
                    "不得改写、合并或省略任何命令。每个分段最多 2560 UTF-8 字节，支持工具参数时"
                    "对每条分段命令使用 max_output_tokens=4096 和 login=false。"
                    "完成所有分段并核对分段内容与固定 Git 差异，再提交审查回执。"
                    "分段命令或取证受阻时按实际原因返回 blocked。"
                )
        prompt = (
            f"你是协调进程。只通过原生 spawn_agent 启动一名 {_ROLES[stage]}，"
            "agent_type 必须精确匹配，"
            "不得 fork 上下文或指定 model、reasoning_effort。"
            "把以下宿主核准编号、范围及原始任务材料完整交给子角色。"
            "只通过原生 wait 等待同一个子角色结束，超时继续等该子角色。禁止自行执行、再次委派、"
            "通知、查阅、调用其他工具或修改子角色回执。子角色结束后简短确认。\n"
            + json.dumps(context, ensure_ascii=False)
            + "\n原始任务材料\n"
            + message
            + recovery_note
        )

        def started() -> None:
            token = _VERIFIED_ROLE_LAUNCH.set((task_id, stage, run.call_id if run else ""))
            try:
                on_started()
            finally:
                _VERIFIED_ROLE_LAUNCH.reset(token)
            if revision is not None and session.expected_effort is not None:
                from workbench.logger.llm_log import log_pilot_role_settings

                log_pilot_role_settings(task_id, session.role, revision, session.expected_effort)

        session = _Session(
            stage,
            profile,
            prompt,
            started,
            review_command=context.get("immutable_diff_command"),
            review_patch=patch,
            recovery_segments=(
                segments.commands
                if segments is not None and (is_large_review or review_recovery is not None)
                else None
            ),
            allow_review_prefix=is_large_review,
            expected_model=role_settings.model
            if configured and role_settings is not None
            else None,
            expected_effort=role_settings.effort
            if configured and role_settings is not None
            else None,
        )
        args = [
            executable,
            "app-server",
            "--stdio",
            "-c",
            "features.multi_agent=true",
            "-c",
            "features.multi_agent_v2=true",
            "-c",
            "agents.max_threads=2",
            "-c",
            "agents.max_depth=1",
            "-c",
            "mcp_servers={}",
            "-c",
            'web_search="disabled"',
            "-c",
            'approval_policy="never"',
            "-c",
            _LOCAL_ONLY,
            "-c",
            f'shell_environment_policy.set.{CHILD_MARKER}="1"',
        ]
        for feature in (
            "apps",
            "plugins",
            "memories",
            "hooks",
            "browser_use",
            "computer_use",
            "image_generation",
            "request_permissions_tool",
        ):
            args.extend(("--disable", feature))
        if stage in ("manager", "design"):
            args.extend(("--disable", "shell_tool"))
        if stage == "design":
            args.extend(("--disable", "view_image"))
            args.extend(
                ("-c", f"agents.pilot_tester.description={_toml_string(_DESIGN_DESCRIPTION)}")
            )
        elif stage == "tester":
            tester_args = pilot_tester_role_args()
            args.extend(tester_args[:2] if configured else tester_args)
        elif stage == "reviewer":
            with _REVIEWER_FILE.open("rb") as role_file:
                description = json.dumps(tomllib.load(role_file)["description"], ensure_ascii=False)
            args.extend(("-c", f"agents.pilot_reviewer.description={description}"))
            if not configured:
                args.extend(
                    (
                        "-c",
                        f"agents.pilot_reviewer.config_file={json.dumps(_REVIEWER_FILE.as_posix())}",
                    )
                )
        should_reserve_manager = configured and stage == "manager"
        clean_finish = False
        try:
            with ExitStack() as resources:
                if configured or stage == "design":
                    temp = resources.enter_context(TemporaryDirectory(prefix="jobpilot-role-"))
                    override_file, inherits_model = _write_role_override(
                        stage, role_settings, Path(temp)
                    )
                    session.expected_role_file = override_file
                    if inherits_model and role_settings is not None:
                        session.expected_parent_model = role_settings.model
                    config_file = _toml_string(override_file.as_posix())
                    args.extend(("-c", f"agents.{session.role}.config_file={config_file}"))
                env = build_child_environment()
                args.extend(_pilot_mcp_overrides(args, _ROOT, env, ceil(timeout_seconds)))
                if should_reserve_manager:
                    _reserve_manager_settings(task_id)
                try:
                    process = subprocess.Popen(
                        args,
                        cwd=_ROOT,
                        env=env,
                        bufsize=0,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                    )
                except OSError:
                    if should_reserve_manager:
                        _release_unstarted_manager_settings(task_id)
                        raise PilotNativeRunError(
                            "定制项目经理原生进程创建失败，可用原任务重试"
                        ) from None
                    raise
                child = resources.enter_context(process)
                try:
                    _exchange(child, session, timeout_seconds)
                finally:
                    if child.poll() is None:
                        child.kill()
                        child.wait()
            report = session.report()
            if should_reserve_manager:
                _confirm_manager_settings(task_id, report)
            clean_finish = True
            if (
                on_truncated_review is not None
                and isinstance(run, PilotReviewRun)
                and patch is not None
                and segments is not None
                and (session.review_output_incomplete or session.review_output_complete)
                and (
                    not is_large_review
                    or session.recovery_segments_seen != segments.commands.keys()
                )
            ):
                returned = _obj(parse_unique_json(report))
                if (
                    returned.get("status") == "blocked"
                    and returned.get("summary") == "output_truncated"
                ):
                    on_truncated_review(PilotReviewEvidence(run, patch))
            return report
        except (ConnectionError, EOFError):
            raise PilotNativeProtocolError("无法核实原生进程通信") from None
        except (OSError, subprocess.SubprocessError):
            raise PilotNativeRunError("无法核实原生进程运行或退出") from None
        finally:
            if (
                stage != "reviewer"
                and stage != "design"
                and session.bound
                and session.turn is not None
            ):
                metrics = session.turn.metrics(clean_finish=clean_finish) if binding else {}
                metrics.update(binding)
                try:
                    log_pilot_native_metrics(task_id, stage, metrics)
                except Exception:
                    with suppress(OSError, ValueError):
                        print("WARNING | 未确认原生角色计量日志写入", file=sys.stderr)
    finally:
        _RUN_LOCK.release()
