"""开发 LLM 独立日志。只接收固定事件和运行指标，不接收模型正文。"""

from __future__ import annotations

import json
import logging
import re
import sys
import traceback
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from itertools import combinations
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from threading import RLock
from typing import TYPE_CHECKING, Annotated, Any, Literal, LiteralString, override
from uuid import uuid4

from pydantic import StringConstraints

from .command_labels import is_command_action
from .event_labels import (
    FAILURE_REASONS,
    MATERIAL_FAILURES,
    RECEIPT_ISSUES,
    TOOL_TYPES,
    is_model_label,
    is_request_summary,
    is_tool_name,
)
from .plan_issue import is_plan_issue
from .tool_names import DYNAMIC_FAILURE_REASONS, TOOL_SUBTYPES
from .workflow_progress import WorkflowProgress

if TYPE_CHECKING:
    from backend.config import DevelopmentLogSettings


INCIDENT_LIMIT = 128

DESKTOP_FAILURES: dict[str, tuple[LiteralString, LiteralString]] = {
    "capture": ("desktop.capture.failed", "桌面 Codex 采集未完成"),
    "tool": ("desktop.tool.failed", "桌面 Codex 工具调用失败"),
    "test": ("desktop.test.failed", "桌面 Codex 测试未通过"),
    "review": ("desktop.review.failed", "桌面 Codex 审查发现问题"),
    "execution": ("desktop.execution.failed", "桌面 Codex 执行失败"),
    "timeout": ("desktop.timeout.failed", "桌面 Codex 调用超时"),
    "delivery": ("desktop.delivery.failed", "桌面 Codex 交付失败"),
}

PILOT_REQUEST_ID = re.compile(r"[0-9a-f]{32}")
type PilotNativeStage = Literal["manager", "developer", "tester"]
PILOT_NATIVE_EVENTS: dict[PilotNativeStage, tuple[LiteralString, LiteralString]] = {
    "manager": ("pilot.native.manager.metrics", "已记录原生项目经理计量"),
    "developer": ("pilot.native.developer.metrics", "已记录原生开发计量"),
    "tester": ("pilot.native.tester.metrics", "已记录原生独测计量"),
}
PILOT_NATIVE_MESSAGES = dict(PILOT_NATIVE_EVENTS.values())
PILOT_NATIVE_COUNTERS = frozenset(
    {
        "input_tokens",
        "cached_input_tokens",
        "output_tokens",
        "elapsed_ms",
        "tool_count",
        "failed_tool_count",
    }
)
PILOT_NATIVE_FIELDS = PILOT_NATIVE_COUNTERS | {
    "native_complete",
    "native_round",
    "native_revision",
    "native_attempt",
}
PILOT_ROLE_SETTINGS_EVENT = "pilot.role.settings"
PILOT_ROLE_SETTINGS_MESSAGE = "已记录角色运行配置"
PILOT_SETTINGS_ROLES = {
    "pilot": "总控 Agent",
    "pilot_manager": "项目经理",
    "pilot_developer": "开发 Agent",
    "pilot_tester": "测试 Agent",
    "pilot_reviewer": "只读审查 Agent",
}
PILOT_SETTINGS_EFFORTS = {"low": "低", "medium": "中", "high": "高"}
PILOT_ROLE_SETTINGS_FIELDS = frozenset({"settings_role", "settings_revision", "settings_effort"})
PILOT_STAGE_MESSAGES: dict[LiteralString, LiteralString] = {
    "pilot.plan.requested": "总控 Agent 开始判断规划",
    "pilot.plan.dispatched": "总控 Agent 同意委派项目经理",
    "pilot.plan.clarify": "总控 Agent 需要澄清需求",
    "pilot.plan.blocked": "总控 Agent 未批准规划委派",
    "pilot.plan.failed": "总控 Agent 规划判断失败",
    "pilot.plan.interrupted": "总控 Agent 规划判断中断",
    "pilot.plan.unconfirmed": "总控 Agent 规划判断待核实",
    "pilot.manager.ready": "已校验项目经理的需求分析与任务拆分",
    "pilot.manager.clarify": "项目经理回执需要澄清需求",
    "pilot.manager.blocked": "项目经理回执说明规划受阻",
    "pilot.manager.failed": "项目经理运行失败",
    "pilot.manager.interrupted": "项目经理运行中断",
    "pilot.manager.unconfirmed": "项目经理回执未确认",
    "pilot.manager.invalid": "项目经理回执校验失败",
    "pilot.review.started": "总控 Agent 开始复核规划",
    "pilot.review.completed": "总控 Agent 复核通过",
    "pilot.review.clarify": "总控 Agent 复核后需要澄清需求",
    "pilot.review.stopped": "总控 Agent 复核后停止交接",
    "pilot.review.failed": "总控 Agent 规划复核失败",
    "pilot.review.interrupted": "总控 Agent 规划复核中断",
    "pilot.review.unconfirmed": "总控 Agent 规划复核待核实",
    "pilot.launch.paths.blocked": "开工受阻，核对计划路径与批准范围",
    "pilot.launch.permission.blocked": "开工受阻，核实本轮写入授权与权限",
    "pilot.launch.settings.blocked": "开工受阻，核对角色设置与可用配置",
    "pilot.launch.workspace.blocked": "开工受阻，核实工作区占用与原任务状态",
    "pilot.launch.baseline.blocked": "开工受阻，重新核对工作区与批准基线",
    "pilot.codex.started": "原聊天的 Codex 已接手开发",
    "pilot.codex.ready": "原聊天的 Codex 已送验，等待工作台独测",
    "pilot.codex.manual.started": "原聊天的 Codex 已获人工授权接回本轮返修",
    "pilot.codex.repair.started": "原聊天的 Codex 已接手返修",
    "pilot.codex.completed": "原聊天的 Codex 已完成开发和交付验证",
    "pilot.codex.blocked": "原聊天的 Codex 开发受阻",
    "pilot.codex.failed": "原聊天的 Codex 开发失败",
    "pilot.codex.interrupted": "原聊天的 Codex 开发中断",
    "pilot.developer.claimed": "开发 Agent 已认领，启动待核实",
    "pilot.coverage.claimed": "开发 Agent 已认领同轮补测，启动待核实",
    "pilot.developer.started": "开发 Agent 已接手开发",
    "pilot.developer.ready": "开发 Agent 已回传，等待独立验收",
    "pilot.developer.completed": "开发 Agent 交付已验收",
    "pilot.developer.blocked": "开发 Agent 开发受阻",
    "pilot.developer.failed": "开发 Agent 开发或验收失败",
    "pilot.developer.interrupted": "开发 Agent 开发中断",
    "pilot.tester.claimed": "测试 Agent 已认领，启动待核实",
    "pilot.tester.retry_claimed": "同候选独测续测已认领，启动待核实",
    "pilot.tester.recovery_claimed": "同候选独测恢复已认领，启动待核实",
    "pilot.tester.check.passed": "已保存一项通过证据，整轮待签收",
    "pilot.tester.check.failed": "已保存一项失败证据，整轮待签收",
    "pilot.tester.check.unverified": "已保存一项未核实结果，整轮待签收",
    "pilot.tester.check.unconfirmed": "独测检查会话或候选核验异常",
    "pilot.tester.storage.unconfirmed": "独测证据读写未确认",
    "pilot.tester.communication.unconfirmed": "独测通信中断或回执协议异常",
    "pilot.tester.report.unconfirmed": "独测回执格式校验失败",
    "pilot.tester.receipt.unconfirmed": "独测回执与签收证据未核实",
    "pilot.tester.execution.unconfirmed": "独测执行或进程退出未确认",
    "pilot.tester.started": "测试 Agent 已接手独立测试",
    "pilot.tester.passed": "独立测试已通过，等待只读审查",
    "pilot.tester.failed": "独立测试失败",
    "pilot.tester.blocked": "独立测试受阻",
    "pilot.tester.timeout.blocked": "独测超时，核实退出与获批时限",
    "pilot.tester.limit.blocked": "独测超时，无法提高时限续测",
    "pilot.tester.stream.blocked": "独测断流，核对原调用和回执",
    "pilot.tester.tool.blocked": "独测工具不可用，核实恢复条件",
    "pilot.tester.evidence.blocked": "独测缺证，不可直接续测",
    "pilot.tester.mixed.blocked": "独立测试受阻，含已确认失败",
    "pilot.tester.interrupted": "独立测试已中断",
    "pilot.workflow.preflight.blocked": "正式独测前的环境或关键验收检查受阻",
    "pilot.preflight.initial.environment.blocked": "首次独测预检受阻，核实检查环境",
    "pilot.preflight.initial.timeout.blocked": "首次独测预检超时，核实执行状态与获批时限",
    "pilot.preflight.initial.tool.blocked": "首次独测预检工具异常，核实工具可用性",
    "pilot.preflight.initial.stream.blocked": "首次独测预检断流，核实调用状态和回执",
    "pilot.preflight.initial.evidence.blocked": "首次独测预检缺证，补齐可核验的检查结果",
    "pilot.preflight.initial.failed.blocked": "首次独测预检断言失败，修复后重新核验",
    "pilot.preflight.initial.coverage.blocked": "首次独测预检受阻，补齐验收项与检查的对应关系",
    "pilot.preflight.retry.environment.blocked": "续测预检受阻，核实检查环境",
    "pilot.preflight.retry.timeout.blocked": "续测预检超时，核实执行状态与获批时限",
    "pilot.preflight.retry.tool.blocked": "续测预检工具异常，核实工具可用性",
    "pilot.preflight.retry.stream.blocked": "续测预检断流，核实调用状态和回执",
    "pilot.preflight.retry.evidence.blocked": "续测预检缺证，补齐可核验的检查结果",
    "pilot.preflight.retry.failed.blocked": "续测预检断言失败，修复后重新核验",
    "pilot.preflight.retry.coverage.blocked": "续测预检受阻，补齐验收项与检查的对应关系",
    "pilot.audit.disabled": "工作台已关闭，未认领只读审查",
    "pilot.audit.claimed": "只读审查已认领，启动待核实",
    "pilot.audit.retry_claimed": "已认领同候选只读续审，启动待核实",
    "pilot.audit.started": "独立只读审查已接手",
    "pilot.audit.passed": "独立只读审查通过",
    "pilot.audit.blocked": "独立只读审查受阻",
    "pilot.audit.defects": "独立只读审查发现缺陷",
    "pilot.repair.reviewing": "总控 Agent 正在核对返修依据",
    "pilot.repair.stopped": "总控 Agent 已停止自动返修",
    "pilot.repair.exhausted": "三轮返修额度已用尽，等待人工处理",
    "pilot.repair.1.claimed": "开发 Agent 已认领第 1 轮返修",
    "pilot.repair.2.claimed": "开发 Agent 已认领第 2 轮返修",
    "pilot.repair.3.claimed": "开发 Agent 已认领第 3 轮返修",
}

# 多项受阻仍是一条阶段事件。仅组合既有白名单，不接收动态诊断正文。
for _prefix, _causes in (
    ("pilot.tester", ("evidence", "limit", "mixed", "stream", "timeout", "tool")),
    ("pilot.preflight.initial", ("evidence", "failed", "stream", "timeout", "tool")),
):
    for _count in range(2, len(_causes) + 1):
        for _group in combinations(_causes, _count):
            PILOT_STAGE_MESSAGES[f"{_prefix}.{'.'.join(_group)}.blocked"] = "。".join(
                PILOT_STAGE_MESSAGES[f"{_prefix}.{cause}.blocked"] for cause in _group
            )


@dataclass(slots=True)
class IncidentBuffer:
    """只在异常发生时落下最近一次同类调用的上下文，普通调用不占错误配额。"""

    events: list[dict[str, object]] = field(default_factory=list)
    contexts: dict[tuple[object, ...], dict[str, object]] = field(default_factory=dict)
    failures: int = 0
    truncated: bool = False

    def record(self, event: str, row: dict[str, object]) -> None:
        key = (event.partition(".")[0], row.get("agent_call_id"), row.get("role"))
        if event.endswith(".requested"):
            self.contexts.pop(key, None)
            if len(self.contexts) >= INCIDENT_LIMIT:
                self.contexts.pop(next(iter(self.contexts)))
                self.truncated = True
            self.contexts[key] = row
            return
        if self.failures >= INCIDENT_LIMIT:
            self.truncated = True
            return
        if context := self.contexts.pop(key, None):
            self.events.append(context)
        self.events.append(row)
        self.failures += 1


@dataclass(slots=True)
class _RequestTrace:
    request_id: str
    handler: _EventFile | None = None
    incidents: IncidentBuffer = field(default_factory=IncidentBuffer)
    standalone_event: str | None = None


def is_failure_event(event: str, level: str, status: object) -> bool:
    return (
        event.startswith("agent.review.")
        or event.endswith((".failed", ".invalid", ".blocked", ".error", "_failed"))
        or level in ("ERROR", "CRITICAL")
        or status in ("error", "failed", "blocked", "unavailable")
    )


INCIDENT_FIELDS = {
    "timestamp",
    "level",
    "event",
    "request_id",
    "role",
    "stage",
    "model",
    "model_source",
    "agent_call_id",
    "status",
    "elapsed_ms",
    "failure_reason",
    "tool",
    "tool_name",
}


def is_incident(event: str, level: str, status: object) -> bool:
    return is_failure_event(event, level, status) or event in {
        "codex.timeout",
        "log.unavailable",
        "knowledge.unavailable",
        "codex.warning",
        "agent.conflict",
        "retrieval.lexical",
        "retrieval.hybrid",
        "retrieval.rules",
        "agent.defects",
        "agent.defects.repeated",
        "agent.empty",
        "tool.unconfirmed",
        "agent.repair.limit",
        "retrieval.fallback",
        "stream.warning",
        "retrieval.search_unavailable",
        "intent.unavailable",
        "codex.requested",
        "gemma.requested",
    }


def request_incidents(request_id: str) -> dict[str, object]:
    """只向当前请求收尾提供脱敏事件，缺少记录不推断成功。"""
    with _lock:
        trace = _request.get()
        if not trace or trace.request_id != request_id:
            return {"events": [], "gap": True}
        return {
            "events": list(trace.incidents.events),
            "gap": trace.incidents.truncated or not trace.handler,
        }


type AgentCallId = Annotated[
    str, StringConstraints(strip_whitespace=False, pattern=r"^[0-9a-f]{32}$")
]


@dataclass(slots=True)
class _AgentCall:
    request: _RequestTrace | None
    role: StrEnum
    call_id: AgentCallId


_logger = logging.getLogger("jobpilot_llm")
_logger.setLevel(logging.WARNING)
_logger.propagate = False
_lock = RLock()
_request: ContextVar[_RequestTrace | None] = ContextVar("development_request", default=None)
_agent_call: ContextVar[_AgentCall | None] = ContextVar("development_agent_call", default=None)
_active: DevelopmentLogSettings | None = None
LLM_LOG_FILE = "llm.jsonl"
REQUEST_ID_PATTERN = re.compile(r"[a-zA-Z0-9_.-]{1,64}")
ITEM_ID_PATTERN = re.compile(r"item_[0-9]{1,10}")
_TOOL_EVENTS = {"tool.started", "tool.completed", "tool.failed", "tool.unconfirmed"}
_METRICS = {
    "authorized",
    "elapsed_ms",
    "role_count",
    "exit_code",
    "file_count",
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "gemma_tokens",
    "before_tokens",
    "after_tokens",
}
_RESPONSE_METRICS = {"first_input_tokens", "first_cached_input_tokens", "responses"}
EVENT_LABELS: dict[str, set[str] | frozenset[str]] = {
    "entry": {"chat", "manual"},
    "intent": {"discussion", "draft", "execution", "clarify", "unsupported"},
    "status": {
        "routed",
        "unavailable",
        "error",
        "clarify",
        "unsupported",
        "blocked",
        "failed",
        "completed",
    },
    "sandbox": {"workspace-write", "read-only", "danger-full-access"},
    "stage": {"intent", "agent"},
    "tool": TOOL_TYPES,
}


def is_event_label(
    event: str, key: str, value: str, tool: object, tool_name: object = None, status: object = None
) -> bool:
    """写入和读取都校验标签与其所属事件，防止自由文本通过新增字段进入监测台。"""
    if key == "build_id":
        return event == "request.started" and re.fullmatch(r"[0-9a-f]{16}", value) is not None
    if key == "request_summary":
        return event == "request.started" and is_request_summary(value)
    if key == "plan_issue":
        return event == "agent.plan.failed" and is_plan_issue(value)
    if key == "receipt_issue":
        return event in ("execution.invalid", "agent.review.invalid") and value in (
            RECEIPT_ISSUES.values()
        )
    if key == "tool_name":
        return event in _TOOL_EVENTS and is_tool_name(tool, value)
    if key == "tool_action":
        return (
            event in _TOOL_EVENTS
            and tool == "command_execution"
            and is_command_action(tool_name, value)
        )
    if key == "failure_reason":
        if event in ("material.read", "material.diff", "material.test", "material.handoff"):
            return status == "failed" and value in MATERIAL_FAILURES.values()
        return (
            event == "tool.failed"
            and isinstance(tool, str)
            and tool in TOOL_TYPES
            and (
                value in FAILURE_REASONS
                or (
                    tool == "dynamic_tool_call"
                    and isinstance(tool_name, str)
                    and tool_name in TOOL_SUBTYPES
                    and value in DYNAMIC_FAILURE_REASONS
                )
            )
            and (value != "检索无匹配" or (tool == "command_execution" and tool_name == "rg"))
        )
    return value in EVENT_LABELS.get(key, set())


def is_agent_call_event(event: str) -> bool:
    """调度、创建和复用也可能带角色，但不属于一次实际调用。"""
    return event in {
        "agent.started",
        "agent.empty",
        "agent.defects",
        "material.read",
        "material.diff",
        "material.reread",
        "material.diff_reread",
    } or event.startswith(
        (
            "agent.review.",
            "chain.",
            "model.",
            "codex.",
            "gemma.",
            "turn.",
            "tool.",
            "retrieval.",
            "stream.",
            "execution.",
        )
    )


def get_llm_log_directory(settings: DevelopmentLogSettings) -> Path:
    """读写双方按相同配置定位开发日志，此处不创建目录。"""
    return settings.directory or Path.home() / ".jobpilot" / "development"


def get_request_id() -> str:
    trace = _request.get()
    return trace.request_id if trace else "-"


def current_call() -> tuple[StrEnum, str] | None:
    """只读本次宿主分派的角色和调用编号，不接受外部标识。"""
    call = _agent_call.get()
    if call and call.request is not None and call.request is _request.get():
        return call.role, call.call_id
    return None


def is_current_request(request_id: object) -> bool:
    """编号必须属于当前请求。日志中的占位符不能作为分派凭据。"""
    return (
        isinstance(request_id, str)
        and request_id != "-"
        and REQUEST_ID_PATTERN.fullmatch(request_id) is not None
        and request_id == get_request_id()
    )


def is_request_tracked(request_id: object) -> bool:
    """确认本轮开始事件已写入开发日志，且尚未发现文件写入故障。"""
    trace = _request.get()
    with _lock:
        return (
            trace is not None
            and is_current_request(request_id)
            and trace.handler is not None
            and trace.handler in _logger.handlers
            and _logger.isEnabledFor(logging.INFO)
        )


@contextmanager
def request_context(request_id: str | None = None) -> Iterator[str]:
    """为一次开发调用分配独立编号，允许宿主提供已有的内部编号。"""
    if not request_id or not REQUEST_ID_PATTERN.fullmatch(request_id):
        request_id = uuid4().hex
    trace = _RequestTrace(request_id)
    token = _request.set(trace)
    try:
        yield request_id
    finally:
        # 已复制到工作线程的上下文也不能在请求结束后继续使用这次分派。
        trace.handler = None
        _request.reset(token)


@contextmanager
def agent_call_context(request_id: str, role: StrEnum) -> Iterator[AgentCallId]:
    """仅将本次宿主编号绑定到原请求及指定角色，调用方不能指定编号。"""
    call = _AgentCall(_request.get() if is_current_request(request_id) else None, role, uuid4().hex)
    token = _agent_call.set(call)
    try:
        yield call.call_id
    finally:
        # 已复制到读流线程的上下文也须失效。
        call.request = None
        _agent_call.reset(token)


class _Console(logging.Handler):
    @override
    def emit(self, record: logging.LogRecord) -> None:
        # 只写标准错误，命令行的标准输出留给最终 JSON。
        with suppress(OSError, ValueError):
            if sys.stderr is not None:
                print(self.format(record), file=sys.stderr, flush=True)


class _EventFile(TimedRotatingFileHandler):
    @override
    def emit(self, record: logging.LogRecord) -> None:
        # log_event 持锁直到同步写入结束。标准库在写入或轮转失败时调用 handleError。
        trace = _request.get()
        event = record.__dict__.get("llm_event", {}).get("event", "")
        if trace and (
            event in ("request.started", "request.confirmed", "request.resumed")
            or event == trace.standalone_event
        ):
            trace.handler = self
        super().emit(record)

    @override
    def handleError(self, record: logging.LogRecord) -> None:
        trace = _request.get()
        if trace:
            trace.handler = None
        # logging 默认错误处理可能打印整个记录和异常原文。
        with suppress(OSError, ValueError):
            if sys.stderr is not None:
                print("WARNING | 开发 LLM 日志写入失败", file=sys.stderr)


class _JsonFormatter(logging.Formatter):
    @override
    def format(self, record: logging.LogRecord) -> str:
        return json.dumps(record.__dict__["llm_event"], ensure_ascii=False, allow_nan=False)


_console = _Console()
_console.setFormatter(logging.Formatter("%(levelname)s | %(request_id)s | %(message)s"))
_logger.addHandler(_console)


def shutdown_llm_logging() -> None:
    """释放本模块自己的文件，启动前及关闭后保留告警输出。"""
    global _active
    with _lock:
        for handler in list(_logger.handlers):
            if handler is not _console:
                _logger.removeHandler(handler)
                handler.close()
        _active = None
        _logger.setLevel(logging.WARNING)


def configure_llm_logging(settings: DevelopmentLogSettings) -> None:
    """同一配置只打开一次，重配不影响其他日志器。"""
    global _active
    with _lock:
        if _active == settings:
            return
        shutdown_llm_logging()
        _logger.setLevel(settings.level)
        _active = settings
        try:
            directory = get_llm_log_directory(settings)
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / LLM_LOG_FILE
            if path.is_symlink() or (path.exists() and path.stat().st_nlink > 1):
                raise OSError("开发日志文件不能指向其他文件")
            handler = _EventFile(
                path, when="midnight", backupCount=settings.backup_count, encoding="utf-8"
            )
        except OSError:
            log_event(
                "log.unavailable", "开发 LLM 日志文件不可用，保留终端输出", level=logging.WARNING
            )
            return
        handler.setFormatter(_JsonFormatter())
        _logger.addHandler(handler)


def log_desktop_failure(kind: str) -> str:
    """确认无工作台请求的桌面事件写入文件，不为其创建分派编号。"""
    event, message = DESKTOP_FAILURES[kind]
    _write_standalone_event("-", event, message, logging.ERROR)
    return event


def log_pilot_stage(event: LiteralString, *, request_id: str | None = None) -> None:
    """仅写固定阶段事件，独立的宿主回执须确认写入原编号。"""
    if not PILOT_REQUEST_ID.fullmatch(request_id if request_id is not None else get_request_id()):
        raise ValueError("总控阶段事件需使用本轮规划编号")
    message = PILOT_STAGE_MESSAGES[event]
    if event.endswith((".failed", ".invalid")):
        level = logging.ERROR
    elif event.endswith((".interrupted", ".unconfirmed", ".blocked", ".stopped", ".exhausted")):
        level = logging.WARNING
    else:
        level = logging.INFO
    if request_id is None:
        log_event(event, message, level=level)
    else:
        _write_standalone_event(request_id, event, message, level)


def _write_standalone_event(
    request_id: str,
    event: LiteralString,
    message: LiteralString,
    level: int,
    **fields: int | bool | str,
) -> None:
    trace = _RequestTrace(request_id, standalone_event=event)
    token = _request.set(trace)
    try:
        with _lock:
            log_event(event, message, level=level, exc_info=False, **fields)
            if trace.handler is None or trace.handler not in _logger.handlers:
                raise RuntimeError("未确认独立开发事件写入")
    finally:
        _request.reset(token)


def checked_pilot_native_metrics(fields: dict[str, object], *, event: str) -> dict[str, int | bool]:
    """只保留固定的计量字段。相互依赖的数字必须同时通过校验。"""
    data: dict[str, int | bool] = {}
    round_number = fields.get("native_round")
    if "native_round" in fields and (
        type(round_number) is not int or not 0 <= round_number < 2**53
    ):
        return {"native_complete": False}
    revision, attempt = fields.get("native_revision"), fields.get("native_attempt")
    if "native_revision" in fields or "native_attempt" in fields:
        if (
            type(round_number) is not int
            or type(revision) is not int
            or not 0 <= revision < 2**53
            or event == PILOT_NATIVE_EVENTS["manager"][0]
            or (event == PILOT_NATIVE_EVENTS["developer"][0] and "native_attempt" in fields)
            or (
                event == PILOT_NATIVE_EVENTS["tester"][0]
                and (type(attempt) is not int or attempt not in (0, 1))
            )
        ):
            return {"native_complete": False}
    for name in PILOT_NATIVE_COUNTERS:
        value = fields.get(name)
        if type(value) is int and 0 <= value < 2**53:
            data[name] = value
    token_fields = {"input_tokens", "cached_input_tokens", "output_tokens"}
    if (
        not token_fields <= data.keys()
        or data["cached_input_tokens"] > data["input_tokens"]
        or data["input_tokens"] + data["output_tokens"] >= 2**53
    ):
        for name in token_fields:
            data.pop(name, None)
    if data.get("failed_tool_count", 0) > data.get("tool_count", -1):
        data.pop("failed_tool_count", None)
    data["native_complete"] = (
        fields.get("native_complete") is True and data.keys() == PILOT_NATIVE_COUNTERS
    )
    if type(round_number) is int:
        data["native_round"] = round_number
    if type(revision) is int:
        data["native_revision"] = revision
    if type(attempt) is int:
        data["native_attempt"] = attempt
    return data


def log_pilot_native_metrics(
    task_id: str, stage: PilotNativeStage, metrics: dict[str, object]
) -> None:
    if not PILOT_REQUEST_ID.fullmatch(task_id):
        raise ValueError("原生计量需使用本轮规划编号")
    event, message = PILOT_NATIVE_EVENTS[stage]
    _write_standalone_event(
        task_id, event, message, logging.INFO, **checked_pilot_native_metrics(metrics, event=event)
    )


def checked_pilot_role_settings(fields: dict[str, object]) -> dict[str, int | str]:
    """只保留版本、受信角色和握手确认的档位。"""
    role, revision, effort = (
        fields.get("settings_role"),
        fields.get("settings_revision"),
        fields.get("settings_effort"),
    )
    if (
        type(role) is not str
        or role not in PILOT_SETTINGS_ROLES
        or type(revision) is not int
        or not 0 <= revision < 2**53
        or type(effort) is not str
        or effort not in PILOT_SETTINGS_EFFORTS
    ):
        raise ValueError("角色运行配置证据无效")
    return {"settings_role": role, "settings_revision": revision, "settings_effort": effort}


def log_pilot_role_settings(request_id: str, role: str, revision: int, effort: str) -> None:
    """记录可信运行入口核实的角色、配置版本和档位。"""
    if not PILOT_REQUEST_ID.fullmatch(request_id):
        raise ValueError("角色运行配置需使用本轮规划编号")
    data = checked_pilot_role_settings(
        {"settings_role": role, "settings_revision": revision, "settings_effort": effort}
    )
    _write_standalone_event(
        request_id, PILOT_ROLE_SETTINGS_EVENT, PILOT_ROLE_SETTINGS_MESSAGE, logging.INFO, **data
    )


def log_event(
    event: LiteralString,
    message: LiteralString,
    *,
    level: int = logging.INFO,
    exc_info: bool = False,
    **fields: str | int | float | bool | WorkflowProgress[Any] | None,
) -> None:
    """事件名和中文说明只能使用代码常量。动态值仅允许已知标识和数值。"""
    if not _logger.isEnabledFor(level):
        return
    if event in PILOT_NATIVE_MESSAGES:
        # 即使调用通用日志入口，原生计量也只有这一套固定字段和说明。
        if not PILOT_REQUEST_ID.fullmatch(get_request_id()):
            return
        message = PILOT_NATIVE_MESSAGES[event]
        exc_info = False
        fields = dict(checked_pilot_native_metrics(dict(fields), event=event))
    elif event == PILOT_ROLE_SETTINGS_EVENT:
        if not PILOT_REQUEST_ID.fullmatch(get_request_id()):
            return
        message = PILOT_ROLE_SETTINGS_MESSAGE
        exc_info = False
        fields = dict(checked_pilot_role_settings(dict(fields)))
    data: dict[str, object] = {}
    model, source = fields.pop("model", None), fields.pop("model_source", None)
    if is_model_label(event, model, source):
        data.update(model=model, model_source=source)
    for key, value in fields.items():
        if event in PILOT_NATIVE_MESSAGES and key in PILOT_NATIVE_FIELDS:
            data[key] = value
        elif event == PILOT_ROLE_SETTINGS_EVENT and key in PILOT_ROLE_SETTINGS_FIELDS:
            data[key] = value
        elif key in _METRICS and type(value) in (int, float, bool):
            data[key] = value
        elif (
            event == "turn.completed"
            and key in _RESPONSE_METRICS
            and type(value) is int
            and 0 <= value < 2**53
        ):
            data[key] = value
        elif isinstance(value, str):
            if key == "role" and isinstance(value, StrEnum):
                # 只接受调用方已解析的枚举，拒绝直接记录模型给出的未知角色文本。
                data[key] = value.value
            elif key == "item_id" and ITEM_ID_PATTERN.fullmatch(value):
                data[key] = value
            elif is_event_label(
                event, key, value, fields.get("tool"), fields.get("tool_name"), fields.get("status")
            ):
                data[key] = value
    if exc_info and (error := sys.exception()) is not None:
        data["error_type"] = type(error).__name__
        data["stack"] = [
            f"{Path(frame.f_code.co_filename).name}:{number} {frame.f_code.co_name}"
            for frame, number in traceback.walk_tb(error.__traceback__)
        ]
    request_id = get_request_id()
    call = _agent_call.get()
    if (
        call is not None
        and call.request is not None
        and call.request is _request.get()
        and fields.get("role") is call.role
        and is_agent_call_event(event)
    ):
        data["agent_call_id"] = call.call_id
    entry = {
        "timestamp": datetime.now().astimezone().isoformat(timespec="milliseconds"),
        "level": logging.getLevelName(level),
        "request_id": request_id,
        "event": event,
        "message": message,
        **data,
    }
    progress = fields.get("progress")
    if event == "request.workflow" and isinstance(progress, WorkflowProgress):
        # 流程统计不进入终端、异常或可导出的事件字段。写入前重新核对嵌套标签。
        checked = WorkflowProgress[StrEnum].model_validate(
            progress.model_dump(mode="python", by_alias=True)
        )
        entry["progress"] = checked.model_dump(mode="json", exclude_none=True)
    details = "".join(f" | {key}={value}" for key, value in data.items() if key != "stack")
    with _lock:
        _logger.log(
            level, "%s%s", message, details, extra={"request_id": request_id, "llm_event": entry}
        )
        trace = _request.get()
        if (
            trace
            and trace.handler
            and is_incident(event, logging.getLevelName(level), data.get("status"))
        ):
            trace.incidents.record(event, {k: v for k, v in entry.items() if k in INCIDENT_FIELDS})
