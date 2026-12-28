"""可信桌面宿主在单个临时 App Server 中启动、核对并计量一名原生角色。"""

import json
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable
from contextlib import suppress
from math import ceil
from pathlib import Path
from threading import Lock
from time import monotonic, monotonic_ns, sleep
from typing import Any, Literal

from backend.config import get_development_settings
from workbench.agents.pilot import PilotDecision
from workbench.agents.pilot_tester import pilot_tester_role_args
from workbench.logger import configure_llm_logging
from workbench.logger.command_labels import _unwrap_shell
from workbench.logger.llm_log import PilotNativeStage, log_pilot_native_metrics
from workbench.logger.swe_tools import TOOL_TYPES, ToolReading, ToolStatus
from workbench.logger.swe_usage import TurnMeter
from workbench.models.codex_workspace import (
    CHILD_MARKER,
    build_child_environment,
    resolve_codex_cli,
)
from workbench.models.event_stream import READ_SIZE, EventLines
from workbench.models.swe_driver import PILOT_PERMISSION_PROFILE, _pilot_mcp_overrides
from workbench.monitor.backend.json_body import parse_unique_json

from . import pilot_developer as developer
from .confirm_delivery import _git_commit
from .pilot_repair import find_pilot_repair_history
from .pilot_review import PilotReviewRun, verify_pilot_review_candidate
from .pilot_submissions import (
    get_pilot_owner,
    has_recorded_submission,
    require_pilot_host,
    validate_submission_id,
)
from .pilot_test_checks import PILOT_CHECK_COMMAND, probe_pilot_check_mailbox
from .pilot_tester import PilotTesterRun, verify_pilot_tester_candidate
from .task_store import read_task_store
from .workspace_write import workspace_scope

_ROOT = Path(__file__).resolve().parents[2]
type _RoleStage = PilotNativeStage | Literal["reviewer"]
type _RoleRun = developer.PilotDeveloperRun | PilotTesterRun | PilotReviewRun
_ROLES = {
    "manager": "pilot_manager",
    "developer": "pilot_developer",
    "tester": "pilot_tester",
    "reviewer": "pilot_reviewer",
}
_WORKSPACE_PROFILE = ":workspace"
_LOCAL_ONLY = "sandbox_workspace_write.network_access=false"
_REVIEWER_FILE = _ROOT / "workbench" / "agents" / "pilot-reviewer.toml"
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
_MAX_TOOLS = 4096
_RUN_LOCK = Lock()
type _Object = dict[str, Any]


class PilotNativeRunError(RuntimeError):
    """协议或结束状态无法核实。原宿主应保留原任务占用并核对现场。"""


def preflight_pilot_tester() -> bool:
    """认领前用相同工作区沙箱和固定入口核对信箱读写，不启动模型。"""
    require_pilot_host()
    settings = get_development_settings()
    if not settings.enabled:
        return False
    try:
        executable = resolve_codex_cli(settings)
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

        return probe_pilot_check_mailbox(_ROOT, run_probe)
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


def _observed_review_diff(item: _Object, expected: str) -> bool:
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
        or "diff --git " not in item["aggregatedOutput"]
    ):
        return False
    try:
        _, body = _unwrap_shell(item["command"].strip())
    except ValueError:
        return False
    return re.sub(r"[ \t]+", " ", body.strip(" \t")) == expected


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
    ) -> None:
        self.role = _ROLES[stage]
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
        self.review_command = review_command
        self.review_diff_read = False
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
                    raise PilotNativeRunError("原生运行出现未知应答、审批或宿主工具请求")
                self.pending.remove(rpc_id)
                self.response(rpc_id, message["result"])
            elif isinstance(method, str):
                self.notify(method, _obj(message.get("params")), monotonic_ns())
            else:
                raise PilotNativeRunError("原生协议缺少消息类型")
        except PilotNativeRunError as error:
            self.error = error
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
            if self.review_command and self.bound and method == "item/completed":
                self.review_diff_read |= _observed_review_diff(
                    _obj(params.get("item")), self.review_command
                )
        else:
            raise PilotNativeRunError("原生子角色计量早于轮次启动")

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
        if self.review_command and not self.review_diff_read:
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
        raise PilotNativeRunError("原生进程缺少执行管道")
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
            if child.wait(timeout=max(0.01, deadline - monotonic())) != 0 or not session.done:
                raise PilotNativeRunError("原生进程提前关闭或非正常退出")
            return
        if session.error is not None:
            raise session.error
        if session.lines.has_dropped_lines:
            raise PilotNativeRunError("原生协议存在缺失事件")
        if session.done and not target.closed:
            target.close()
        if session.outgoing:
            written = target.write(session.outgoing)
            if written:
                del session.outgoing[:written]
        if not chunk:
            sleep(0.01)


def _native_round(run: developer.PilotDeveloperRun | PilotTesterRun | None) -> int:
    if run is None:
        return 0
    developer_call = run.developer_call_id if isinstance(run, PilotTesterRun) else run.call_id
    return next(
        (
            record.round_number
            for record in find_pilot_repair_history(task_id=run.task_id)
            if record.repair_call_id == developer_call
        ),
        0,
    )


def _approved_context(
    task_id: str,
    stage: _RoleStage,
    run: _RoleRun | None,
    dispatch: PilotDecision | None,
) -> _Object:
    owner = get_pilot_owner()
    with read_task_store() as db:
        if db is None or not has_recorded_submission(db, task_id, owner):
            raise PermissionError("无法核实原工作台提交或宿主")
        if stage == "manager" and run is None and isinstance(dispatch, PilotDecision):
            if dispatch.task_id == task_id and dispatch.action == "plan":
                return {"task_id": task_id}
        elif (
            stage == "developer"
            and dispatch is None
            and isinstance(run, developer.PilotDeveloperRun)
        ):
            if run.task_id == task_id and developer._has_runs(db):
                row = db.execute(
                    "SELECT allowed_paths, baseline_commit FROM pilot_developer_runs "
                    "WHERE task_id=? AND call_id=? AND state='claimed'",
                    (task_id, run.call_id),
                ).fetchone()
                writer = db.execute(
                    "SELECT request_id FROM workspace_writers WHERE scope=?",
                    (workspace_scope(_ROOT),),
                ).fetchone()
                if (
                    row is not None
                    and writer == (task_id,)
                    and developer._current_commit() == row[1]
                ):
                    paths = developer._checked_paths(
                        developer._PATHS.validate_json(row[0], strict=True)
                    )
                    if paths:
                        return run.model_dump() | {"allowed_paths": sorted(paths)}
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
            return run.model_dump() | {
                "baseline_commit": baseline,
                "changed_paths": reviewed_paths,
                "immutable_diff_command": (
                    "git --no-pager --no-replace-objects diff --no-ext-diff --no-textconv "
                    f"{baseline} {run.candidate_tree}"
                ),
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
    timeout_seconds: float = 600,
) -> str:
    """原宿主同步发起一次调用，成功返回已核对来源的原始角色回执。"""
    require_pilot_host()
    validate_submission_id(task_id)
    if (
        authorized is not True
        or stage not in _ROLES
        or (
            permission_profile is not None
            and (permission_profile != PILOT_PERMISSION_PROFILE or stage in ("manager", "reviewer"))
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
        round_number = 0 if isinstance(run, PilotReviewRun) else _native_round(run)
        settings = get_development_settings()
        if not settings.enabled:
            raise PermissionError("工作台开发调用未启用")
        configure_llm_logging(settings.logging)
        executable = resolve_codex_cli(settings)
        profile = permission_profile or (
            ":read-only" if stage in ("manager", "reviewer") else _WORKSPACE_PROFILE
        )
        prompt = (
            f"你是协调进程。只通过原生 spawn_agent 启动一名 {_ROLES[stage]}，"
            "agent_type 必须精确匹配，"
            "不得 fork 上下文。把以下宿主核准编号、范围及原始任务材料完整交给子角色。"
            "只通过原生 wait 等待同一个子角色结束，超时继续等该子角色。禁止自行执行、再次委派、"
            "通知、查阅、调用其他工具或修改子角色回执。子角色结束后简短确认。\n"
            + json.dumps(context, ensure_ascii=False)
            + "\n原始任务材料\n"
            + message
        )
        session = _Session(
            stage, profile, prompt, on_started, review_command=context.get("immutable_diff_command")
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
        if stage == "manager":
            args.extend(("--disable", "shell_tool"))
        if stage == "tester":
            args.extend(pilot_tester_role_args())
        elif stage == "reviewer":
            with _REVIEWER_FILE.open("rb") as role_file:
                description = json.dumps(tomllib.load(role_file)["description"], ensure_ascii=False)
            args.extend(
                (
                    "-c",
                    f"agents.pilot_reviewer.description={description}",
                    "-c",
                    f"agents.pilot_reviewer.config_file={json.dumps(_REVIEWER_FILE.as_posix())}",
                )
            )
        clean_finish = False
        try:
            env = build_child_environment()
            args.extend(_pilot_mcp_overrides(args, _ROOT, env, ceil(timeout_seconds)))
            with subprocess.Popen(
                args,
                cwd=_ROOT,
                env=env,
                bufsize=0,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            ) as child:
                try:
                    _exchange(child, session, timeout_seconds)
                finally:
                    if child.poll() is None:
                        child.kill()
                        child.wait()
            report = session.report()
            clean_finish = True
            return report
        except (OSError, subprocess.SubprocessError):
            raise PilotNativeRunError("无法核实原生进程运行或退出") from None
        finally:
            if stage != "reviewer" and session.bound and session.turn is not None:
                metrics = session.turn.metrics(clean_finish=clean_finish)
                metrics["native_round"] = round_number
                try:
                    log_pilot_native_metrics(task_id, stage, metrics)
                except Exception:
                    with suppress(OSError, ValueError):
                        print("WARNING | 未确认原生角色计量日志写入", file=sys.stderr)
    finally:
        _RUN_LOCK.release()
