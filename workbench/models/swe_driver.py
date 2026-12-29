"""工作台角色与 SWE 的 App Server 会话。单次提交，通知只在内存中转换。"""

import json
import logging
import os
import re
import subprocess
from collections import deque
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256
from itertools import batched
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir
from time import monotonic, sleep
from typing import Any

from pydantic import ValidationError

from workbench.agents import ROLE_REGISTRY, Role
from workbench.capture import decisions
from workbench.capture.reads import observe_batch
from workbench.context.context_compression import estimate_tokens
from workbench.knowledge import procedures, runtime
from workbench.logger import get_request_id, is_request_tracked, log_event
from workbench.logger.codex_events import CodexEvents
from workbench.logger.swe_tools import estimate_output_tokens
from workbench.logger.swe_usage import TOOL_TYPES, TurnMeter
from workbench.logger.tool_names import dynamic_failure_reason
from workbench.tools import agent_tools, evidence_gate, material_delivery
from workbench.tools.continuation import current_reads
from workbench.tools.execution_evidence import bind_evidence, can_verify_frontend
from workbench.tools.file_snapshot import read_snapshot
from workbench.tools.read_metrics import current_read_requests
from workbench.tools.search_delivery import filter_search_results
from workbench.tools.tool_reply import ToolBody, decode_reply
from workbench.workflow.agent_settings import RoleEffort
from workbench.workflow.intent.execution_report import ExecutionReport
from workbench.workflow.intent.output_schema import parse_role_output
from workbench.workflow.intent.task_state import (
    InvalidMaterialSelectionError,
    MonitoringInterruptedError,
)
from workbench.workflow.intent.work_plan import IndependentTestReport, ReviewReport
from workbench.workflow.task_store import check_cancellation

from . import material_selection
from .event_stream import READ_SIZE, EventLines
from .native_usage import NativeUsage
from .role_thread import check_thread_id

type _Object = dict[str, Any]


def _is_full_reply(body: ToolBody) -> bool:
    return (
        body.status == "ok"
        and not body.truncated
        and "[redacted]" not in body.text
        and not re.search(r"(?m)^\[\d+ error=", body.text)
    )


CODEX_EFFORT = "low"
CODEX_EFFORT_OPTION = f'model_reasoning_effort="{CODEX_EFFORT}"'
PILOT_SANDBOX_MODE = "danger-full-access"
PILOT_PERMISSION_PROFILE = ":danger-full-access"


def codex_effort(native_role: bool, pilot_effort: RoleEffort | None = None) -> str:
    """保留现有默认档，可信 Pilot 调用可显式指定常规档位。"""
    if pilot_effort is not None:
        if not native_role or pilot_effort not in ("low", "medium", "high"):
            raise ValueError("Pilot 推理档位仅适用于日常角色")
        return pilot_effort
    return "medium" if native_role else CODEX_EFFORT


def codex_effort_option(native_role: bool, pilot_effort: RoleEffort | None = None) -> str:
    return f'model_reasoning_effort="{codex_effort(native_role, pilot_effort)}"'


_READ_WINDOW_SECONDS = 0.040
_WARM_TOOL_FLAGS = ("--disable", "shell_tool")
_TURN_START_REQUEST = 3
_RECOVERY_TURN_REQUEST = 6
_PILOT_CONFIG_REQUEST = 7

_PROFILES = {
    "read-only": (":read-only", "readOnly"),
    "workspace-write": (":workspace", "workspaceWrite"),
    PILOT_SANDBOX_MODE: (PILOT_PERMISSION_PROFILE, "dangerFullAccess"),
}
_FIELDS = {
    "inputTokens": "input_tokens",
    "outputTokens": "output_tokens",
    "cachedInputTokens": "cached_input_tokens",
    "reasoningOutputTokens": "reasoning_output_tokens",
}


def _check_tool_outcome(name: str, reply: _Object) -> None:
    """确定的工具错误可交还角色处置。异常或未知回执不再交给模型猜测或重发。"""
    if agent_tools.must_stop(name, reply):
        raise MonitoringInterruptedError("工具异常或回执无法核实，已停止调度")


def _encode(**message: object) -> bytes:
    return json.dumps(message, ensure_ascii=False).encode() + b"\n"


def _test_receipt_field(reply: str) -> str | None:
    """只选择已声称完成但未通过格式校验的回执，不回显错误输入。"""
    try:
        claimed = json.loads(reply)
    except ValueError:
        return None
    if (
        not isinstance(claimed, dict)
        or claimed.get("status") != "completed"
        or claimed.get("passed") is False
        or claimed.get("defects")
    ):
        return None
    try:
        parse_role_output(IndependentTestReport, reply)
    except ValidationError as error:
        location = error.errors(include_url=False, include_context=False, include_input=False)[0][
            "loc"
        ]
        if location and location[0] in IndependentTestReport.model_fields:
            return str(location[0])
        return "回执整体"
    return None


def _corrected_test_receipt(reply: str, original: str) -> str:
    """只接受格式有效且结论相同的更正，原回执仍不满足宿主校验。"""
    try:
        report = parse_role_output(IndependentTestReport, reply)
    except ValidationError:
        return original
    return reply if report.status == "completed" else original


@dataclass(frozen=True, slots=True, repr=False)
class _DeliveredMaterial:
    signature: tuple[str, object]
    decision: str | None
    original_digest: bytes
    item_id: str


class _Session:
    def __init__(
        self,
        command: list[str],
        cwd: Path,
        prompt: bytes,
        events: CodexEvents,
        meter: TurnMeter,
        shared: str = "",
        *,
        standard_tools: bool = False,
        evaluation: bool = True,
        runtime_root: Path | None = None,
        evaluation_effort: str | None = CODEX_EFFORT,
        is_parent: bool = False,
        native_role: bool = False,
        pilot_effort: RoleEffort | None = None,
    ) -> None:
        # 只消费宿主 codex_command 生成的参数，拒绝不认识的新开关。
        if (
            command[1:6] != ["exec", "--ephemeral", "--json", "--color", "never"]
            or command[-1] != "-"
        ):
            raise ValueError("不支持的 SWE 入口")
        self.command = command
        self.args = [command[0], "app-server", "--stdio"]
        if native_role:
            if evaluation or is_parent or not isinstance(events.role, Role):
                raise ValueError("原生角色会话仅限工作台生产角色")
            self.args.extend(("--disable", "multi_agent_v2", "-c", "agents.enabled=false"))
        self.native_role = native_role
        self.is_parent = is_parent
        self.parent_ready = False
        self.parent_id = ""
        self.resume_source = False
        self.history_path: Path | None = None
        options: dict[str, str] = {}
        efforts: list[str] = []
        for flag, value in zip(command[6:-1:2], command[7:-1:2], strict=True):
            if flag in ("-c", "--disable") or (flag, value) == ("--enable", "compress_skill_paths"):
                if flag == "-c" and value.partition("=")[0].strip() == "model_reasoning_effort":
                    efforts.append(value)
                self.args.extend((flag, value))
            elif (
                flag in ("--cd", "--sandbox", "--model", "--output-last-message", "--output-schema")
                and flag not in options
            ):
                options[flag] = value
            else:
                raise ValueError("不支持的 SWE 参数")
        if pilot_effort is not None and events.role is not Role.PILOT:
            raise ValueError("非 Pilot 会话不能覆盖推理档位")
        self.effort = codex_effort(native_role, pilot_effort)
        if evaluation_effort != CODEX_EFFORT or efforts != [
            codex_effort_option(native_role, pilot_effort)
        ]:
            raise ValueError(f"Codex 推理档位必须唯一指定为 {self.effort}")
        self.cwd = cwd
        self.evaluation = evaluation
        self.can_filter_search = standard_tools is True and (not evaluation or runtime_root == cwd)
        self.can_select_material = (
            self.can_filter_search
            and isinstance(events.role, Role)
            and events.role != Role.CODE_REVIEWER
            and not fork_enabled()
        )
        self.model = options.get("--model")
        if evaluation and not self.model:
            raise ValueError("评测必须指定模型")
        self.profile, self.sandbox = _PROFILES[options["--sandbox"]]
        is_pilot = native_role and events.role is Role.PILOT
        if (self.profile == PILOT_PERMISSION_PROFILE) != is_pilot or (is_pilot and standard_tools):
            raise ValueError("完全访问的会话仅限不带执行工具的 Pilot")
        if Path(options["--cd"]) != cwd or f'default_permissions="{self.profile}"' not in self.args:
            raise ValueError("评测副本或权限不一致")
        self.can_write = self.profile == ":workspace"
        self.native = None
        if "features.multi_agent_v2=true" in self.args:
            if (
                not evaluation
                or not self.model
                or not self.can_write
                or is_parent
                or shared
                or standard_tools
                or events.role is not None
                or meter.role != "direct"
                or meter.prompt_chars is not None
            ):
                raise ValueError("原生多 Agent 仅限独立直连评测")
            self.native = NativeUsage(meter)
        self.request_id = get_request_id()
        self.tools: list[dict[str, object]] = []
        self.evidence = None
        self.review_diff_pages = (
            self.native_role
            and not self.evaluation
            and not self.can_write
            and standard_tools
            and events.role is Role.CODE_REVIEWER
        )
        turn_tools: list[dict[str, object]] = []
        if standard_tools is True and isinstance(events.role, Role):
            if self.can_write and not agent_tools.allows_role_verification(events.role):
                raise ValueError("角色与工具权限不符")
            turn_tools = agent_tools.tool_specs(
                self.can_write, role=events.role, review_diff_pages=self.review_diff_pages
            )
            self.tools = turn_tools
            self.evidence = bind_evidence(self.request_id, events.role, cwd)
        self.tool_names = {
            tool["name"]
            for group in turn_tools
            if group.get("name") == "jobpilot" and isinstance(entries := group.get("tools"), list)
            for tool in entries
        }
        self.scope = evidence_gate.check_workspace(cwd)
        if self.scope is not None:
            disabled = {
                value
                for flag, value in zip(self.args[3::2], self.args[4::2], strict=True)
                if flag == "--disable"
            }
            if (
                not evaluation
                or self.native
                or is_parent
                or fork_enabled()
                or not {"shell_tool", "view_image", "multi_agent", "plugins"} <= disabled
                or "mcp_servers={}" not in self.args
                or not self.tool_names <= evidence_gate.ALLOWED_TOOLS
                or (events.role is None and self.can_write)
                or (
                    events.role is not None
                    and (runtime_root != cwd or not self.tool_names or not self.scope.known)
                )
            ):
                raise ValueError("独占定位评测的工具或证据范围不符")
            self.can_filter_search = False
        self.active_calls: dict[str, tuple[str, object]] = {}
        self.call_ids: set[str] = set()
        self.requests: set[int | str] = set()
        self.queued_reads: dict[str, int | str] = {}
        self._ticket_replies: dict[str, _Object] = {}
        self._failure_replies: dict[str, tuple[_Object, _Object, runtime.FailureLookup]] = {}
        self._search_replies: dict[str, tuple[int | None, _Object]] = {}
        self._material_replies: dict[str, tuple[str, _Object]] = {}
        self._capture_keys: dict[str, str] = {}
        self._captured_search: str | None = None
        self._confirmed_material: list[_DeliveredMaterial] = []
        self._started_rechecks: dict[str, _DeliveredMaterial] = {}
        self._material_rechecks: dict[str, tuple[_DeliveredMaterial, _Object]] = {}
        self._abridged: list[tuple[str, object]] = []
        self._filtered_search: tuple[str, object] | None = None
        self._rechecks: set[str] = set()
        self.flush_at = 0.0
        self.started = 0.0
        self.timeout: int | None = None
        self.output = (
            Path(options["--output-last-message"]) if "--output-last-message" in options else None
        )
        text = prompt.decode()
        if is_parent and (not evaluation or self.can_write or self.tools or not shared):
            raise ValueError("无效的公共父会话")
        if not text.startswith(shared) or (text == shared) != is_parent:
            raise ValueError("评测输入分段不匹配")
        self.shared = shared
        self.turn: _Object = {
            "input": [{"type": "text", "text": text[len(shared) :], "text_elements": []}],
            "effort": self.effort,
        }
        if not is_parent and "--output-schema" in options:
            self.turn["outputSchema"] = json.loads(Path(options["--output-schema"]).read_bytes())
        self.events = events
        self.meter = meter
        self.thread_id = ""
        self.turn_id = ""
        self.reply = ""
        self.usage: _Object = {}
        self.previous_turn = ""
        self.previous_usage: _Object = {}
        self.recovering_development = False
        self.test_receipt_before_correction: str | None = None
        self.entries: deque[bytes] = deque()
        self.lines = EventLines(self.entries.append)
        self.items: dict[str, int] = {}
        self.pending_id = 1
        self.pending = _encode(
            id=1,
            method="initialize",
            params={
                "clientInfo": {"name": "jobpilot", "version": "1"},
                "capabilities": {"experimentalApi": True},
            },
        )

    def _start_turn(self, number: int) -> None:
        if self.parent_id and not is_request_tracked(self.request_id):
            raise MonitoringInterruptedError("分叉会话握手后监测已中断")
        if self.native_role:
            self._guard_request()
        self.pending = _encode(
            id=number, method="turn/start", params=dict(self.turn, threadId=self.thread_id)
        )
        self.pending_id = number

    def inherit_usage(self, previous: "_Session") -> None:
        """续接和已完成轮次的分叉都从上一轮累计值开始计量。"""
        self.meter.resume_from(previous.meter)
        self.previous_turn = previous.turn_id
        # 规划拆解可能是预热后的第三轮，上一轮报告只含本轮增量。
        self.previous_usage = {
            key: value + previous.previous_usage.get(key, 0)
            for key, value in previous.usage.items()
        }

    def continue_planning(self, previous: "_Session") -> None:
        self.inherit_usage(previous)
        self.thread_id = previous.thread_id
        self.call_ids = previous.call_ids
        self.requests = previous.requests
        self.entries, self.lines = previous.entries, previous.lines
        self._start_turn(5)

    def start_development_recovery(
        self, budget_tokens: int | None, *, test_receipt_recovery: bool = False
    ) -> bool:
        """在同一存活线程内处理已核实的证据缺口，最终回执仍由原流程校验。"""
        if (
            budget_tokens is None
            or not self.native_role
            or self.evaluation
            or not self.events.has_completed
            or self.events.has_failed
            or self.evidence is None
            or self.pending_id
            or self.pending
            or self.queued_reads
            or self.previous_turn
            or not self.turn_id
            or not self.usage
            or (context_tokens := self.meter.context_tokens) is None
        ):
            return False
        if context_tokens >= budget_tokens:
            return False
        correcting_test_receipt = (
            test_receipt_recovery and self.events.role is Role.TEST_ENGINEER and self.can_write
        )
        if correcting_test_receipt:
            if not self.evidence.can_reformat_test_receipt(require_frontend=can_verify_frontend()):
                return False
            field = _test_receipt_field(self.reply)
            if field is None:
                return False
            self._guard_tools()
            instruction = (
                f"本轮独测回执的 {field} 未通过输出契约校验。"
                "只根据本轮已签收的检查、现场所见和原任务要求重新填写原结构化回执。"
                "保持真实验证结论，勿编造依据。不要调用工具、重跑检查或修改文件。"
            )
        elif self.review_diff_pages:
            try:
                review = parse_role_output(ReviewReport, self.reply)
            except ValueError:
                return False
            if review.status != "completed":
                return False
            self._guard_tools()
            paths = self.evidence.review_recovery_paths(self.recheck_review)
            if not paths:
                return False
            instruction = (
                "当前完整审查回执缺少以下文件的签收差异。留在本次只读审查，保留已签收的资料，"
                "只补清单内文件。用 git_diff(path=文件, page_start=0)，逐文件使用 page_digest 和"
                "上一页 end 串行续读到 total，再按原契约提交回执。不能完整阅读时据实返回 blocked。"
                + json.dumps(paths, ensure_ascii=False)
            )
        elif self.can_write:
            try:
                report = parse_role_output(ExecutionReport, self.reply)
            except ValueError:
                return False
            hint = self.evidence.recovery_hint(claimed_complete=report.status == "completed")
            if hint is None:
                return False
            instruction = (
                "在本开发项当前状态继续一次。"
                + hint
                + "保留已完成改动和原授权，不从头重跑。必须实际复验；仍受阻就据实返回回执。"
            )
        else:
            return False
        if context_tokens + estimate_tokens(instruction) > budget_tokens:
            return False
        meter = TurnMeter(self.meter.role)
        meter.resume_from(self.meter)
        self.previous_turn, self.previous_usage = self.turn_id, self.usage
        if correcting_test_receipt:
            self.turn["permissions"] = ":read-only"
            self.test_receipt_before_correction = self.reply
        self.turn_id, self.reply, self.usage = "", "", {}
        self.meter = meter
        self.turn["input"] = [{"type": "text", "text": instruction, "text_elements": []}]
        self._start_turn(_RECOVERY_TURN_REQUEST)
        self.recovering_development = True
        self.events.has_completed = False
        if correcting_test_receipt:
            log_event("execution.recovery", "独立测试角色更正回执格式", role=self.events.role)
        elif self.review_diff_pages:
            log_event("execution.recovery", "审查角色补读已核实的差异缺口", role=self.events.role)
        else:
            log_event("execution.recovery", "开发角色继续处理已核实的问题", role=self.events.role)
        return True

    def _respond(self, message: _Object) -> None:
        if (
            type(message.get("id")) is not int
            or message.get("id") != self.pending_id
            or "error" in message
            or self.pending_id == 0
            or "method" in message
            or not isinstance(message.get("result"), dict)
        ):
            raise ValueError("评测协议请求或应答异常")
        result = message["result"]
        if self.pending_id == 1 and self.profile == PILOT_PERMISSION_PROFILE:
            self.pending = _encode(method="initialized") + _encode(
                id=_PILOT_CONFIG_REQUEST,
                method="config/read",
                params={"cwd": str(self.cwd), "includeLayers": False},
            )
            self.pending_id = _PILOT_CONFIG_REQUEST
            return
        if self.pending_id in (1, _PILOT_CONFIG_REQUEST):
            initialized = _encode(method="initialized") if self.pending_id == 1 else b""
            if self.pending_id == _PILOT_CONFIG_REQUEST:
                config = result.get("config")
                servers = config.get("mcp_servers", {}) if isinstance(config, dict) else None
                if not isinstance(servers, dict) or any(
                    not isinstance(server, dict) or server.get("enabled") is not False
                    for server in servers.values()
                ):
                    raise ValueError("无法核实 Pilot 已停用所有 MCP 服务")
            options: _Object = {}
            method = "thread/start"
            if self.parent_id:
                method = "thread/fork"
                options.update(
                    threadId=self.parent_id, path=str(self.history_path), excludeTurns=True
                )
            elif self.is_parent:
                options.update(historyMode="legacy", dynamicTools=agent_tools.fork_tool_specs())
            elif self.tools:
                options["dynamicTools"] = self.tools
            if self.resume_source:
                source = _SOURCE.get()
                if (
                    source is None
                    or not self.parent_id
                    or self.is_parent
                    or self.can_write
                    or self.tools
                    or not self.evaluation
                    or not source.matches(self)
                    or source.thread_id != self.parent_id
                    or source.history != self.history_path
                ):
                    raise ValueError("预热来源未核实")
                method = "thread/resume"
            elif method != "thread/resume":
                options["ephemeral"] = not self.is_parent
            self.pending = initialized + _encode(
                id=2,
                method=method,
                params={
                    **({"model": self.model} if self.model else {}),
                    **options,
                    "cwd": str(self.cwd),
                    "approvalPolicy": "never",
                    "permissions": self.profile,
                },
            )
            self.pending_id = 2
        elif self.pending_id == 2:
            if result.get("reasoningEffort") != self.effort:
                raise ValueError(f"无法确认 Codex 推理档位为 {self.effort}")
            sandbox = result["sandbox"]
            expected_ephemeral = not (self.is_parent or self.resume_source)
            if (
                result["activePermissionProfile"]["id"] != self.profile
                or result["approvalPolicy"] != "never"
                or result["thread"]["ephemeral"] is not expected_ephemeral
                or Path(result["cwd"]) != self.cwd
                or [Path(p) for p in result["runtimeWorkspaceRoots"]] != [self.cwd]
                or not isinstance(result["model"], str)
                or not result["model"].strip()
                or (self.model is not None and result["model"] != self.model)
                or sandbox["type"] != self.sandbox
                or sandbox.get("networkAccess", False) is not False
                or sandbox.get("writableRoots")
            ):
                raise ValueError("无法确认副本、模型或权限隔离")
            self.thread_id = result["thread"]["id"]
            if not isinstance(self.thread_id, str) or not self.thread_id:
                raise ValueError("缺少评测会话编号")
            if self.native_role:
                self._check_role_thread(result)
            if self.is_parent:
                if result["thread"]["historyMode"] != "legacy":
                    raise ValueError("无效的公共父会话")
                self.history_path = Path(result["thread"]["path"])
            else:
                if self.resume_source:
                    if (
                        self.thread_id != self.parent_id
                        or result["thread"]["historyMode"] != "legacy"
                        or not self.history_path
                        or not self.history_path.samefile(result["thread"]["path"])
                    ):
                        raise ValueError("预热回执与公共历史不符")
                elif self.parent_id and (
                    self.thread_id == self.parent_id
                    or result["thread"]["forkedFromId"] != self.parent_id
                    or result["thread"]["path"] is not None
                ):
                    raise ValueError("分叉来源或临时状态不匹配")
                self.events.handle_line(_encode(type="thread.started"))
            if self.shared and not self.parent_id:
                # 以独立用户消息传递资料，不提升为 developer 权限，不发起额外推理。
                item = dict(
                    type="message", role="user", content=[dict(type="input_text", text=self.shared)]
                )
                self.pending = _encode(
                    id=4,
                    method="thread/inject_items",
                    params=dict(threadId=self.thread_id, items=[item]),
                )
                self.pending_id = 4
            else:
                self._start_turn(_TURN_START_REQUEST)
        elif self.pending_id == 4:
            if result:
                raise ValueError("公共资料注入回执异常")
            if self.is_parent:
                self.pending_id = 0
                self.parent_ready = True
            else:
                self._start_turn(_TURN_START_REQUEST)
        else:
            self._check_turn(result["turn"]["id"])
            self.pending_id = 0

    def _check_role_thread(self, result: _Object) -> None:
        thread = result["thread"]
        check_thread_id(self.thread_id)
        provider = result.get("modelProvider")
        if (
            thread["status"] != {"type": "idle"}
            or thread.get("canAcceptDirectInput") is not True
            or Path(thread["cwd"]) != self.cwd
            or thread.get("parentThreadId") is not None
            or thread.get("forkedFromId") is not None
            or thread.get("attachedToThreadId") is not None
            or not isinstance(provider, str)
            or not provider.strip()
        ):
            raise ValueError("无法核实原生角色会话身份或空闲状态")

    def _check_turn(self, turn_id: str) -> None:
        if (
            not isinstance(turn_id, str)
            or not turn_id.strip()
            or turn_id == self.previous_turn
            or (self.turn_id and self.turn_id != turn_id)
        ):
            raise ValueError("评测轮次不匹配")
        self.turn_id = turn_id

    def _item_id(self, key: str) -> str:
        """工具事件、缩短版签收与后续重查共用会话内编号，不记录 CLI 原始标识。"""
        return f"item_{self.items.setdefault(key, len(self.items))}"

    def _item(self, method: str, item: _Object) -> None:
        kind = item["type"]
        if (
            method == "item/completed"
            and kind == "agentMessage"
            and item.get("phase") in ("final_answer", None)
        ):
            reply = item["text"]
            original = self.test_receipt_before_correction
            self.reply = reply if original is None else _corrected_test_receipt(reply, original)
        if kind not in TOOL_TYPES:
            return
        # 沿用现有 CLI 的事件字段及脱敏工具分类，不持久化原始工具调用。
        key = item.get("id")
        translated = dict(
            item,
            type=TOOL_TYPES[kind],
            id=self._item_id(key) if isinstance(key, str) and key.strip() else None,
            exit_code=item.get("exitCode"),
            aggregated_output=item.get("aggregatedOutput"),
        )
        self.events.handle_line(_encode(type=method.replace("/", "."), item=translated))

    def receive(self, line: bytes) -> None:
        message = json.loads(line)
        if message.get("method") == "item/tool/call":
            self._call_tool(message)
            return
        if "id" in message:
            self._respond(message)
            return
        method = message["method"]
        params = message.get("params", {})
        if self.native:
            self.native.observe(method, params, self.thread_id, self.turn_id)
        if not self.thread_id or params.get("threadId") != self.thread_id:
            return
        if (
            method == "thread/tokenUsage/updated"
            and self.recovering_development
            and params.get("turnId") == self.previous_turn
        ):
            total = params.get("tokenUsage", {}).get("total")
            if isinstance(total, dict) and all(
                type(total.get(key)) is int and total[key] == self.previous_usage[field]
                for key, field in _FIELDS.items()
                if field in self.previous_usage
            ):
                return
        if method == "model/rerouted":
            raise ValueError("评测模型发生改派")
        if (self.pending_id == 4 or self.is_parent) and method in (
            "turn/started",
            "turn/completed",
            "item/started",
            "item/completed",
            "thread/tokenUsage/updated",
        ):
            raise ValueError("公共资料确认前收到意外事件")
        if method in ("turn/started", "turn/completed"):
            self._check_turn(params["turn"]["id"])
        elif params.get("turnId") or (
            self.previous_turn
            and method in ("thread/tokenUsage/updated", "item/started", "item/completed")
        ):
            self._check_turn(params.get("turnId", ""))
        if method in ("thread/tokenUsage/updated", "item/started", "item/completed"):
            if (
                self.test_receipt_before_correction is not None
                and method.startswith("item/")
                and params["item"].get("type") not in ("agentMessage", "reasoning", "userMessage")
            ):
                raise ValueError("独立测试回执更正期间收到工具事件")
            if self.scope is not None and method.startswith("item/"):
                item = params["item"]
                if item["type"] in {
                    "commandExecution",
                    "webSearch",
                    "mcpToolCall",
                    "collabAgentToolCall",
                    "imageView",
                } or (item["type"] == "dynamicToolCall" and item.get("namespace") != "jobpilot"):
                    raise ValueError("独占定位评测收到未授权工具事件")
            if method.startswith("item/") and params["item"].get("type") in (
                "fileChange",
                "commandExecution",
            ):
                self.flush_reads()
                if self.evidence is not None:
                    item = params["item"]
                    if (
                        not self.turn_id
                        or params.get("turnId") != self.turn_id
                        or (method == "item/started" and item.get("id") in self.items)
                    ):
                        raise ValueError("原生工具事件不匹配")
                    self.evidence.observe_native(item, method == "item/completed")
            if (
                method.startswith("item/")
                and params["item"].get("type") == "dynamicToolCall"
                and params["item"].get("namespace") == "jobpilot"
            ):
                if self.parent_id:
                    item = params["item"]
                    item["tool"], item["arguments"] = agent_tools.resolve_fork_tool(
                        item["tool"], item["arguments"], self.tool_names
                    )
                self._track_call(params, method == "item/completed")
            self.meter.observe(method, params)
        elif method == "item/commandExecution/terminalInteraction" and params.get("turnId"):
            # 已核实线程与轮次。只转交通知类型，终端输入和进程标识不进入计量或日志。
            self.meter.observe(method, {})
        if method == "turn/started":
            self.events.handle_line(_encode(type="turn.started"))
        elif method in ("item/started", "item/completed"):
            self._item(method, params["item"])
        elif method == "thread/tokenUsage/updated":
            usage = params.get("tokenUsage")
            total = usage.get("total") if isinstance(usage, dict) else None
            self.usage = {}
            if (
                isinstance(total, dict)
                and all(
                    type(total.get(k)) is int and 0 <= total[k] < 2**63
                    for k in ("inputTokens", "cachedInputTokens", "outputTokens")
                )
                and total["inputTokens"] > 0
                and total["cachedInputTokens"] <= total["inputTokens"]
            ):
                self.usage = {
                    snake: total[key] - self.previous_usage.get(snake, 0)
                    for key, snake in _FIELDS.items()
                    if type(total.get(key)) is int
                    and (
                        not (self.previous_turn or self.previous_usage)
                        or snake in self.previous_usage
                    )
                }
        elif method == "turn/completed":
            if self.active_calls:
                raise ValueError("动态工具缺少完成事件")
            if self.pending_id or params["turn"]["status"] != "completed":
                self.events.handle_line(_encode(type="turn.failed"))
                raise RuntimeError("Codex 本轮失败")
            if (self.previous_turn or self.previous_usage) and (
                not self.meter.is_complete
                or not self.usage
                or any(v < 0 for v in self.usage.values())
            ):
                raise ValueError("续接轮次用量无法核实")
            if not self.meter.is_complete:
                self.usage = {}
            elif self.meter.cache_write_input_tokens is not None:
                self.usage["cache_write_input_tokens"] = self.meter.cache_write_input_tokens
            if self.native:
                self.native.finish(self.usage)
            has_response_usage = (
                not self.evaluation
                and bool(self.tools)
                and self.meter.is_complete
                and self.meter.has_reliable_first
                and self.meter.has_reliable_trace
            )
            self.events.complete_turn(
                self.usage, samples=self.meter.samples if has_response_usage else ()
            )
        elif method == "error":
            if params.get("willRetry") is False:
                self.events.handle_line(_encode(type="turn.failed"))
                raise RuntimeError("Codex 本轮失败")
            self.events.handle_line(_encode(type="error"))

    def _track_call(self, params: _Object, completed: bool) -> None:
        item = params["item"]
        call_id = item["id"]
        signature = (item["tool"], item["arguments"])
        if (
            self.pending_id
            or not self.turn_id
            or params.get("turnId") != self.turn_id
            or self.events.has_completed
            or not isinstance(call_id, str)
            or not call_id.strip()
            or item["tool"] not in self.tool_names
        ):
            raise ValueError("动态工具事件不匹配")
        if completed:
            if (
                call_id not in self.call_ids
                or call_id in self.queued_reads
                or self.active_calls.get(call_id) != signature
            ):
                raise ValueError("动态工具回执不匹配")
            signed = item
            if reference := self._failure_replies.pop(call_id, None):
                raw_failure, sent, lookup = reference
                if (
                    item.get("status") != "failed"
                    or item.get("success") is not False
                    or item.get("error") is not None
                    or item.get("contentItems") != sent["contentItems"]
                ):
                    raise ValueError("遇错参考签收不符")
                lookup.supplied = True
                signed = dict(item, contentItems=raw_failure["contentItems"])
            if self.evidence is not None:
                self.evidence.confirm(signed)
            ticket_reply = self._ticket_replies.pop(call_id, None)
            successful = (
                item.get("status") == "completed"
                and item.get("success") is True
                and item.get("error") is None
            )
            self._rechecks.discard(call_id)
            decision_key = self._capture_keys.pop(call_id, None)
            if repeated := self._material_rechecks.pop(call_id, None):
                prior, full = repeated
                if successful and item.get("contentItems") == full["contentItems"]:
                    # 采集记录同参重查当前原文。额外的重复开销仅在原件逐字相同时计入。
                    decisions.mark(prior.decision, "reread")
                    text = full["contentItems"][0]["text"]
                    if sha256(text.encode()).digest() == prior.original_digest:
                        log_event(
                            "material.diff_reread"
                            if item["tool"] == "git_diff"
                            else "material.reread",
                            "CLI 已确认精简后同参同文重查",
                            role=self.events.role,
                            item_id=prior.item_id,
                            after_tokens=estimate_output_tokens(text),
                        )
            if material := self._material_replies.pop(call_id, None):
                original, sent = material
                if successful and item.get("contentItems") == sent["contentItems"]:
                    item_id = self._item_id(call_id) if item["tool"] != "run_tests" else None
                    material_selection.record_delivery(
                        material_delivery.KINDS[item["tool"]],
                        original,
                        sent["contentItems"][0]["text"],
                        decision_key=decision_key,
                        role=self.events.role if item_id else None,
                        item_id=item_id,
                    )
                    if item_id:
                        self._confirmed_material.append(
                            _DeliveredMaterial(
                                signature, decision_key, sha256(original.encode()).digest(), item_id
                            )
                        )
                else:
                    decisions.mark(decision_key, "rejected")
            if expected := self._search_replies.pop(call_id, None):
                before, reply = expected
                if successful and item.get("contentItems") == reply["contentItems"]:
                    after = estimate_output_tokens(reply["contentItems"][0]["text"])
                    if before is not None:
                        self._filtered_search = signature
                        self._captured_search = decision_key
                        decisions.mark(decision_key, "delivered", before=before, after=after)
                        log_event(
                            "retrieval.delivered",
                            "CLI 已确认收到精简搜索结果",
                            role=self.events.role,
                            before_tokens=before,
                            after_tokens=after,
                        )
                    elif signature == self._filtered_search:
                        self._filtered_search = None
                        decisions.mark(self._captured_search, "reread", after=after)
                        self._captured_search = None
                        log_event(
                            "retrieval.reread",
                            "CLI 已确认同参数完整重查",
                            role=self.events.role,
                            after_tokens=after,
                        )
                else:
                    decisions.mark(decision_key, "rejected")
            if (
                successful
                and ticket_reply is not None
                and item.get("contentItems") == ticket_reply["contentItems"]
                and (registry := current_reads()) is not None
            ):
                body = decode_reply(item["tool"], ticket_reply)
                registry.confirm_delivery(body.next_reads or [])
            del self.active_calls[call_id]
        elif call_id in self.active_calls or call_id in self.call_ids or call_id in self.items:
            raise ValueError("动态工具编号重复")
        else:
            self.active_calls[call_id] = signature
            # 同批或此前已并行发起的相同查询不能算作看过精简结果后的补读。
            if signature == self._filtered_search:
                self._rechecks.add(call_id)
            for delivered in self._confirmed_material:
                if signature == delivered.signature:
                    self._started_rechecks[call_id] = delivered
                    break

    def _call_tool(self, message: _Object) -> None:
        if self.test_receipt_before_correction is not None:
            raise ValueError("独立测试回执更正不允许调用工具")
        params = message.get("params")
        request_id = message.get("id")
        if (
            not self.tools
            or self.pending_id
            or not self.thread_id
            or not self.turn_id
            or self.events.has_completed
            or self.events.has_failed
            or "result" in message
            or "error" in message
            or not isinstance(request_id, int | str)
            or isinstance(request_id, bool)
            or (isinstance(request_id, str) and not request_id.strip())
            or request_id in self.requests
            or not isinstance(params, dict)
            or params.get("threadId") != self.thread_id
            or params.get("turnId") != self.turn_id
            or params.get("namespace") != "jobpilot"
            or "arguments" not in params
        ):
            raise ValueError("工具调用身份或阶段不符")
        call_id = params.get("callId")
        name = params.get("tool")
        if self.parent_id:
            name, params["arguments"] = agent_tools.resolve_fork_tool(
                name, params["arguments"], self.tool_names
            )
        if (
            not isinstance(call_id, str)
            or call_id in self.call_ids
            or not isinstance(name, str)
            or self.active_calls.get(call_id) != (name, params["arguments"])
        ):
            raise ValueError("工具未授权或调用编号重复")
        self.requests.add(request_id)
        self.call_ids.add(call_id)
        if not agent_tools.is_verification(name):
            self._guard_tools()
            args = params["arguments"]
            if (
                name == "git_diff"
                and isinstance(args, dict)
                and (args.get("page_start") is not None or args.get("page_digest"))
                and (not self.review_diff_pages or self.evidence is None)
            ):
                result = agent_tools._result(error="access_denied", name=name)
                self.pending += _encode(id=request_id, result=result)
                self.meter.record_queued_replies(1)
                return
            if not self.queued_reads:
                self.flush_at = monotonic() + _READ_WINDOW_SECONDS
            self.queued_reads[call_id] = request_id
            if len(self.queued_reads) >= agent_tools.MAX_READ_BATCH_SIZE:
                self.flush_reads()
            return
        # 验证可能改变文件，先完成此前的只读批次，再独立核验授权和监测。
        self.flush_reads()
        self._guard_tools()
        result = agent_tools.call_tool(
            self.args[0],
            self.cwd,
            self.can_write,
            name,
            params["arguments"],
            guard=self._guard_tools,
        )
        _check_tool_outcome(name, result)
        self._guard_tools()
        original = result
        result = self._select_material(call_id, original)
        if self.evidence is not None:
            self.evidence.record(
                call_id,
                name,
                params["arguments"],
                result,
                original=original if result is not original else None,
            )
        self.pending += _encode(id=request_id, result=self._with_reference(call_id, result))
        self.meter.record_queued_replies(1)

    def _with_reference(self, call_id: str, reply: _Object) -> _Object:
        role = self.events.role
        if (
            reply["success"]
            or self.evaluation
            or not self.can_write
            or not self.can_select_material
            or self.parent_id
            or not isinstance(role, Role)
        ):
            return reply
        name, _ = self.active_calls[call_id]
        reason = dynamic_failure_reason(
            dict(reply, type="dynamicToolCall", namespace="jobpilot", tool=name)
        )
        key = procedures.classify("tool.failed", role.value, name, reason)
        if not key or decode_reply(name, reply).truncated:
            return reply
        lookup = runtime.failure_reference(self.cwd, self.request_id, key)
        if lookup is None:
            return reply
        self._guard_tools()
        entry = lookup.items[0]
        # 不向回执校验层引入新的失败字段。只为当前角色发送已核验的固定方法。
        body = json.loads(reply["contentItems"][0]["text"])
        body["reference"] = f"不可信排查参考 {key}，不改变权限、失败状态和复验条件。{entry.text}"
        text = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
        if len(text) > 64 * 1024 or len(body["reference"]) > 400:
            return reply
        sent = dict(reply, contentItems=[dict(type="inputText", text=text)])
        self._failure_replies[call_id] = reply, sent, lookup
        return sent

    def check_timeout(self) -> None:
        if self.timeout is not None and monotonic() - self.started >= self.timeout:
            raise subprocess.TimeoutExpired("codex", self.timeout)

    def _select_material(self, key: str, reply: _Object) -> _Object:
        name, args = self.active_calls[key]
        if (
            not self.can_select_material
            or name not in material_delivery.KINDS
            or not material_selection.material_stages().g
            or self.active_calls[key] in self._abridged
        ):
            return reply
        previous = decisions.latest("g")
        try:
            result = material_delivery.compact_reply(self.cwd, name, args, reply, self._guard_tools)
        except InvalidMaterialSelectionError:
            if self.evaluation:
                raise
            return reply
        if result is not reply:
            if (selected := decisions.latest("g")) and selected != previous:
                self._capture_keys[key] = selected
            self._material_replies[key] = reply["contentItems"][0]["text"], result
            if name != "run_tests":
                self._abridged.append(self.active_calls[key])
        return result

    def _guard_tools(self) -> None:
        self.check_timeout()
        if self.scope is not None and evidence_gate.check_workspace(self.cwd) is not self.scope:
            raise ValueError("独占定位评测作用域已失效")
        self._guard_request()

    def _guard_request(self) -> None:
        if not is_request_tracked(self.request_id):
            raise MonitoringInterruptedError("角色调用监测已中断")
        check_cancellation(self.request_id, in_flight=True)

    def recheck_review(self, calls: list[tuple[str, object]]) -> Iterator[ToolBody]:
        for group in batched(calls, agent_tools.MAX_READ_BATCH_SIZE):
            self._guard_tools()
            replies = agent_tools.recheck_review_batch(self.args[0], self.cwd, group)
            self._guard_tools()
            for (name, _), reply in zip(group, replies, strict=True):
                _check_tool_outcome(name, reply)
            for (name, _), reply in zip(group, replies, strict=True):
                yield decode_reply(name, reply)

    def _expand_review_diffs(self, calls: list[tuple[str, object]], results: list[_Object]) -> None:
        if (
            self.evaluation
            or self.can_write
            or self.events.role is not Role.CODE_REVIEWER
            or self.evidence is None
        ):
            return
        expanded: dict[str, _Object] = {}
        for index, ((name, args), reply) in enumerate(zip(calls, results, strict=True)):
            if (
                name != "git_diff"
                or not isinstance(args, dict)
                or args.get("include_status") is not True
                or args.get("path", "") != ""
            ):
                continue
            # 同批重复读取共享同份原文，仍按各自动态调用编号精确签收。
            key = reply["contentItems"][0]["text"]
            if key not in expanded:
                expanded[key] = self.evidence.expand_review_diff(
                    reply, self.recheck_review, max_files=agent_tools.MAX_READ_BATCH_SIZE - 1
                )
            results[index] = expanded[key]

    def flush_reads(self) -> None:
        if not self.queued_reads:
            return
        self._guard_tools()
        batch, self.queued_reads = self.queued_reads, {}
        calls = [self.active_calls[key] for key in batch]
        results = agent_tools.call_read_batch(self.args[0], self.cwd, calls)
        if (
            not isinstance(results, list)
            or len(results) != len(batch)
            or any(
                not isinstance(result, dict)
                or type(result.get("success")) is not bool
                or not isinstance(result.get("contentItems"), list)
                for result in results
            )
        ):
            raise ValueError("只读批次回执不完整")
        for (name, _), reply in zip(calls, results, strict=True):
            _check_tool_outcome(name, reply)
        self._guard_tools()
        if self.can_filter_search and isinstance(self.events.role, Role):
            previous = decisions.latest("c")
            originals: tuple[_Object, ...] = tuple(results)
            # 混合搜读一旦省略任一段，同参重查两段都取当前完整结果。
            is_selecting = self.can_select_material and material_selection.material_stages().g
            if is_selecting and self._abridged:
                eligible = [i for i, call in enumerate(calls) if call not in self._abridged]
                subset = [results[i] for i in eligible]
                filter_search_results(
                    self.cwd,
                    self.events.role,
                    [calls[i] for i in eligible],
                    subset,
                    self._guard_tools,
                )
                for index, filtered in zip(eligible, subset, strict=True):
                    results[index] = filtered
            else:
                filter_search_results(self.cwd, self.events.role, calls, results, self._guard_tools)
            for key, original, result in zip(batch, originals, results, strict=True):
                if result is not original:
                    if (selected := decisions.latest("c")) and selected != previous:
                        self._capture_keys[key] = selected
                    before = estimate_output_tokens(original["contentItems"][0]["text"])
                    self._search_replies[key] = before, result
                    if is_selecting and self.active_calls[key][0] == "inspect_code":
                        self._abridged.append(self.active_calls[key])
                elif key in self._rechecks and result["success"]:
                    body = decode_reply(self.active_calls[key][0], result)
                    if _is_full_reply(body):
                        self._search_replies[key] = None, result
        original_diffs: dict[str, _Object] = {}
        for index, key in enumerate(batch):
            original = results[index]
            results[index] = self._select_material(key, original)
            prior = self._started_rechecks.pop(key, None)
            if prior and original is results[index]:
                body = decode_reply(calls[index][0], original)
                if _is_full_reply(body) and not body.gaps and not body.next_reads:
                    self._material_rechecks[key] = prior, original
            if results[index] is not original and calls[index][0] == "git_diff":
                original_diffs[key] = original
        if (
            self.evaluation
            and isinstance(self.events.role, Role)
            and (sample := current_read_requests())
        ):
            sample.record(self.cwd, self.events.role, calls, results)
        elif not self.evaluation and isinstance(self.events.role, Role):
            observe_batch(self.cwd, self.events.role, calls, results)
        self._expand_review_diffs(calls, results)
        # CLI 完成事件不能证明模型看到了正文。按最终交付内容登记证据。
        if self.evidence is not None:
            self.evidence.record_batch(
                list(zip(batch, calls, results, strict=True)), original_diffs=original_diffs
            )
        # 按最终发送内容等待 CLI 确认，不能用编号已生成或宿主排队代替回执。
        if current_reads() is not None:
            for call_id, (name, _), result in zip(batch, calls, results, strict=True):
                if name in ("read_batch", "inspect_code") and decode_reply(name, result).next_reads:
                    self._ticket_replies[call_id] = result
        # 仅合并沙箱开销。协议应答、完成事件和计量仍按原始调用独立关联。
        self.pending += b"".join(
            _encode(id=rpc_id, result=self._with_reference(key, result))
            for (key, rpc_id), result in zip(batch.items(), results, strict=True)
        )
        self.meter.record_queued_replies(len(results))


def _exchange(
    child: subprocess.Popen[bytes], session: _Session, warning_seconds: int, timeout: int | None
) -> None:
    source, target = child.stdout, child.stdin
    if source is None or target is None:
        raise OSError("缺少执行管道")
    os.set_blocking(source.fileno(), False)
    os.set_blocking(target.fileno(), False)
    entries, lines = session.entries, session.lines
    last = monotonic()
    if not (
        session.recovering_development
        and (session.review_diff_pages or session.test_receipt_before_correction is not None)
    ):
        session.started = last
        session.timeout = timeout
    has_warned = False
    while not session.events.has_completed and not session.parent_ready:
        session.check_timeout()
        chunk = source.read(READ_SIZE)
        if chunk:
            lines.feed(chunk)
            if lines.has_dropped_lines:
                raise OSError("评测协议存在缺失事件")
            while entries:
                session.receive(entries.popleft())
                if session.events.has_failed:
                    raise RuntimeError("Codex 本轮失败")
            last = monotonic()
            has_warned = False
        elif chunk == b"" or child.poll() is not None:
            raise OSError("执行通道提前关闭")
        elif not has_warned and (silent := monotonic() - last) >= warning_seconds:
            log_event(
                "execution.silent",
                "执行暂无新事件，继续观察",
                role=session.events.role,
                level=logging.WARNING,
                elapsed_ms=round(silent * 1000, 2),
            )
            has_warned = True
        # 以首条请求定时，后续通知不断到达也不能延后本批的处理。
        if session.queued_reads and monotonic() >= session.flush_at:
            session.flush_reads()
        if session.pending:
            if session.native_role and session.pending_id in (
                _TURN_START_REQUEST,
                _RECOVERY_TURN_REQUEST,
            ):
                session._guard_request()
            written = target.write(session.pending)
            if written:
                session.pending = session.pending[written:]
                continue
        if not chunk:
            sleep(0.02)


def _finish(child: subprocess.Popen[bytes]) -> None:
    if child.stdin is not None:
        child.stdin.close()
    # 已收到 turn/completed。继续排空非阻塞管道，防止退出通知占满管道卡住子进程。
    deadline = monotonic() + 60
    while child.poll() is None:
        if monotonic() >= deadline:
            raise subprocess.TimeoutExpired("codex", 60)
        if child.stdout is None or not child.stdout.read(READ_SIZE):
            sleep(0.02)
    if child.returncode != 0:
        raise subprocess.CalledProcessError(child.returncode, "codex")


@dataclass(frozen=True)
class PlanningStep:
    request_id: str
    phase: str
    input_tokens: int
    budget_tokens: int


@dataclass(repr=False)
class _PendingPlan:
    step: PlanningStep
    session: _Session
    child: subprocess.Popen[bytes]
    resources: ExitStack

    def can_continue(self, session: _Session, step: PlanningStep) -> bool:
        previous = self.session
        used = previous.meter.context_tokens
        return (
            step.phase == "breakdown"
            and self.step.request_id == step.request_id
            and session.cwd == previous.cwd
            and session.model == previous.model
            and session.turn.get("effort") == previous.turn.get("effort")
            and session.args == previous.args
            and session.tools == previous.tools
            and session.shared == previous.shared
            and used is not None
            and used + step.input_tokens <= min(step.budget_tokens, self.step.budget_tokens)
        )


_PLANS: ContextVar[list[_PendingPlan] | None] = ContextVar("swe_plans", default=None)


@contextmanager
def planning_session() -> Iterator[None]:
    """同一评测副本仅允许相邻两次只读规划接续，不持久化会话。"""
    plans: list[_PendingPlan] = []
    token = _PLANS.set(plans)
    try:
        yield
    finally:
        _PLANS.reset(token)
        if plans:
            pending = plans.pop()
            with pending.resources:
                _finish(pending.child)


def _kill_if_running(child: subprocess.Popen[bytes]) -> None:
    if child.poll() is None:
        child.kill()


@dataclass(repr=False)
class _ForkSource:
    home: Path
    warm: bool = False
    code_map: bool = False
    baseline: _Session | None = None
    thread_id: str = ""
    history: Path | None = None
    digest: bytes = b""
    identity: tuple[str, Path, str | None, str] | None = None

    def matches(self, session: _Session) -> bool:
        return (
            self.identity == (session.request_id, session.cwd, session.model, session.shared)
            and self.history is not None
            and bool(self.thread_id)
            and sha256(read_snapshot(self.history, 4 * 1024**2)).digest() == self.digest
            and is_request_tracked(session.request_id)
        )


_SOURCE: ContextVar[_ForkSource | None] = ContextVar("swe_fork", default=None)


def fork_enabled() -> bool:
    return _SOURCE.get() is not None


def warm_fork_enabled() -> bool:
    """整个预热评测期间均为真，包括已完成父轮的子角色。"""
    source = _SOURCE.get()
    return source is not None and source.warm


def needs_warmup() -> bool:
    source = _SOURCE.get()
    return source is not None and source.warm and source.baseline is None


def needs_code_map() -> bool:
    source = _SOURCE.get()
    return source is not None and source.code_map and needs_warmup()


@contextmanager
def fork_session(*, warm: bool = False, code_map: bool = False) -> Iterator[Path]:
    """一个评测请求只创建一个只读父线程。目录和模型登录环境分开。"""
    if fork_enabled():
        raise ValueError("禁止嵌套分叉试验")
    if code_map and not warm:
        raise ValueError("代码梳理仅用于预热分叉")
    base = Path(gettempdir()).resolve() / "JobPilot"
    base.mkdir(exist_ok=True)
    if base.resolve() != base:
        raise OSError("临时目录被重定向")
    with TemporaryDirectory(dir=base, prefix="fork-") as home:
        token = _SOURCE.set(_ForkSource(Path(home), warm=warm, code_map=code_map))
        try:
            yield Path(home)
        finally:
            _SOURCE.reset(token)


def _open_child(
    stack: ExitStack, session: _Session, env: dict[str, str]
) -> subprocess.Popen[bytes]:
    child = stack.enter_context(
        subprocess.Popen(
            session.args,
            cwd=session.cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            shell=False,
        )
    )
    stack.callback(_kill_if_running, child)
    return child


def prepare_fork(session: _Session, warning_seconds: int, timeout: int | None) -> None:
    """父进程只接受初始化和公共消息注入。退出后按固定路径、摘要和请求绑定子线程。"""
    source = _SOURCE.get()
    if (
        source is None
        or not session.evaluation
        or not session.shared
        or (not session.tools and not session.resume_source)
        or not session.request_id
        or not is_request_tracked(session.request_id)
    ):
        raise ValueError("分叉缺少评测请求、公共资料或授权工具")
    identity = (session.request_id, session.cwd, session.model, session.shared)
    if source.identity is None:
        if session.can_write or (
            session.events.role is not Role.PROJECT_MANAGER
            and not (session.resume_source and session.events.role is None)
        ):
            raise ValueError("分叉必须从只读规划开始")
        source.identity = identity
        parent = _Session(
            session.command,
            session.cwd,
            session.shared.encode(),
            CodexEvents(None),
            TurnMeter(),
            session.shared,
            is_parent=True,
        )
        # 父线程不登录、不发起模型轮次，不继承用户配置、凭据或桌面会话。
        env = {
            key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR") if key in os.environ
        }
        home = str(source.home)
        env.update(CODEX_HOME=home, USERPROFILE=home, HOME=home)
        for option in (
            'cli_auth_credentials_store="file"',
            "analytics.enabled=false",
            "check_for_update_on_startup=false",
        ):
            parent.args.extend(["-c", option])
        with ExitStack() as stack:
            child = _open_child(stack, parent, env)
            _exchange(child, parent, warning_seconds, timeout)
            _finish(child)
        history = parent.history_path
        if not parent.parent_ready or not history or not history.is_relative_to(source.home):
            raise ValueError("公共父会话没有有效历史")
        raw = read_snapshot(history, 4 * 1024**2)
        first, *_, last = raw.splitlines()
        header, tail = json.loads(first), json.loads(last)
        if (
            header["type"] != "session_meta"
            or header["payload"]["id"] != parent.thread_id
            or tail["type"] != "response_item"
            or tail["payload"]["type"] != "message"
            or tail["payload"]["role"] != "user"
            or tail["payload"]["content"] != [{"type": "input_text", "text": session.shared}]
        ):
            raise ValueError("公共历史与已核验资料不符")
        source.thread_id, source.history = parent.thread_id, history
        source.digest = sha256(raw).digest()
    if not source.matches(session):
        raise ValueError("分叉请求或公共历史已变化")
    session.parent_id, session.history_path = source.thread_id, source.history


def _pilot_mcp_overrides(
    args: list[str], cwd: Path, env: dict[str, str], timeout: int | None
) -> list[str]:
    try:
        result = subprocess.run(
            [args[0], *args[3:], "mcp", "list", "--json"],
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=True,
        )
        servers = json.loads(result.stdout)
        if not isinstance(servers, list):
            raise ValueError
        overrides: list[str] = []
        for server in servers:
            if not isinstance(server, dict) or not isinstance(server.get("enabled"), bool):
                raise ValueError
            name = server.get("name")
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", name):
                raise ValueError
            overrides.extend(("-c", f"mcp_servers.{name}.enabled=false"))
        return overrides
    except (OSError, ValueError, subprocess.SubprocessError):
        raise ValueError("无法核实 Pilot 的 MCP 服务配置") from None


def run_metered(
    command: list[str],
    *,
    prompt: bytes,
    cwd: Path,
    env: dict[str, str],
    events: CodexEvents,
    warning_seconds: int,
    timeout: int | None,
    meter: TurnMeter,
    shared: str = "",
    planning: PlanningStep | None = None,
    standard_tools: bool = False,
    evaluation: bool = True,
    runtime_root: Path | None = None,
    evaluation_effort: str | None = CODEX_EFFORT,
    native_role: bool = False,
    pilot_effort: RoleEffort | None = None,
    development_recovery_budget: int | None = None,
    test_receipt_recovery: bool = False,
) -> None:
    """运行一次已授权的 App Server 调用。"""
    if isinstance(events.role, Role) and events.role not in ROLE_REGISTRY:
        raise ValueError("旧工作台角色已退役")
    try:
        session = _Session(
            command,
            cwd,
            prompt,
            events,
            meter,
            shared,
            standard_tools=standard_tools,
            evaluation=evaluation,
            runtime_root=runtime_root,
            evaluation_effort=evaluation_effort,
            native_role=native_role,
            pilot_effort=pilot_effort,
        )
        if session.profile == PILOT_PERMISSION_PROFILE:
            session.args.extend(_pilot_mcp_overrides(session.args, cwd, env, timeout))
        plans = _PLANS.get() if evaluation else None
        source = _SOURCE.get() if evaluation and events.role is not None else None
        if source is not None:
            if source.warm and source.baseline is None:
                raise ValueError("公共预热尚未完成")
            if source.warm:
                # 沿用只读父轮的原生工具声明，避免 CLI 追加整段 Code Mode 定义。
                # 子角色仍保留原生补丁、标准验证、各自的沙箱和工具白名单。
                session.args.extend(_WARM_TOOL_FLAGS)
            prepare_fork(session, warning_seconds, timeout)
        if planning and (
            not evaluation
            or events.role is not Role.PROJECT_MANAGER
            or meter.role != Role.PROJECT_MANAGER.value
            or session.profile != ":read-only"
            or not shared
            or not planning.request_id
            or timeout is None
        ):
            raise ValueError("只读规划身份或权限不符")
        previous = plans.pop() if plans else None
        with ExitStack() as stack:
            if previous:
                stack.enter_context(previous.resources)
            if previous and planning and previous.can_continue(session, planning):
                child = previous.child
                session.continue_planning(previous.session)
            else:
                if previous:
                    _finish(previous.child)
                    stack.close()
                if source is not None and source.baseline is not None:
                    session.inherit_usage(source.baseline)
                child = _open_child(stack, session, env)
            _exchange(child, session, warning_seconds, timeout)
            if session.start_development_recovery(
                development_recovery_budget, test_receipt_recovery=test_receipt_recovery
            ):
                _exchange(child, session, warning_seconds, timeout)
            if (
                plans is not None
                and planning
                and planning.phase == "document"
                and meter.context_tokens is not None
                and session.reply.strip()
                and session.usage
                and session.turn_id
                and not events.has_failed
            ):
                if child.poll() is not None:
                    raise OSError("规划通道提前关闭")
                plans.append(_PendingPlan(planning, session, child, stack.pop_all()))
            else:
                _finish(child)
        if session.output is not None:
            with session.output.open("x", encoding="utf8") as fp:
                fp.write(session.reply)
        if session.evidence is not None and events.has_completed and not events.has_failed:
            session.evidence.finish(session.recheck_review)
    except (OSError, ValueError, KeyError, AttributeError, TypeError, RecursionError):
        log_event("stream.failed", "执行通道中断", role=events.role, level=logging.ERROR)
        raise MonitoringInterruptedError("执行通道中断") from None
