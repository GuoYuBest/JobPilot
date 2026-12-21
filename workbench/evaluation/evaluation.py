"""按开发请求累计指标。只处理白名单事件，不保存事件正文或工具参数。"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from workbench.agents import Role
from workbench.logger.llm_log import REQUEST_ID_PATTERN
from workbench.monitor.backend.monitor_events import MonitorEvent
from workbench.workflow.delivery import EvidenceGap

type Outcome = Literal["verified", "routed", "failed", "blocked", "cancelled", "waiting", "unknown"]
_DEVELOPERS = (Role.BACKEND_DEVELOPER, Role.FRONTEND_DEVELOPER)


class Measurements(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, hide_input_in_errors=True)


class RoleUsage(Measurements):
    role: Role | Literal["intent"]
    calls: int = 0
    timed: int = 0
    chain_ms: float = 0
    last_ms: float | None = None
    tokens: int | None = None
    turns: int = 0
    reported: int = 0


class ToolUsage(Measurements):
    name: str
    success: int = 0
    failed: int = 0
    pending: int = 0
    repeated: int = 0
    reasons: dict[str, int] = Field(default_factory=dict)


@dataclass(frozen=True)
class ToolObservation:
    """已配对的工具结果。未确认时可能只有开始事件。"""

    name: str
    status: Literal["success", "failed", "pending"]
    event: MonitorEvent
    opened: MonitorEvent | None = None


class DeliveryEvidence(Measurements):
    status: EvidenceGap | Literal["missing", "unavailable", "log", "pending", "confirmed"]
    revision: int | None = None
    commit_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")
    confirmed_at: AwareDatetime | None = None


class RequestScore(Measurements):
    request_id: str = Field(pattern=f"^{REQUEST_ID_PATTERN.pattern}$")
    started: AwareDatetime
    build_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{16}$")
    intent: Literal["execution", "discussion", "draft", "other"] = "other"
    outcome: Outcome = "unknown"
    developer: bool = False
    delivery: DeliveryEvidence | None = None
    first_pass: bool | None = None
    elapsed_ms: float | None = None
    tokens: int | None = None
    returns: int = 0
    repairs: int = 0
    repair_tokens: int | None = None
    roles: list[RoleUsage] = Field(default_factory=list)
    tools: list[ToolUsage] = Field(default_factory=list)
    events: int = 0


class _Request:
    """首次开始到最近一次恢复的全过程。调用编号只在当前角色的当前轮内有效。"""

    def __init__(
        self, start: MonitorEvent, observe_tool: Callable[[ToolObservation], None] | None
    ) -> None:
        self.score = RequestScore(
            request_id=start.request_id, started=start.timestamp, build_id=start.build_id
        )
        self._roles: dict[str, RoleUsage] = {}
        self._tools: dict[str, ToolUsage] = {}
        self._pending: dict[tuple[str, str], MonitorEvent] = {}
        self._observe_tool = observe_tool
        self._last_failure: tuple[str, str, str] | None = None
        self._resumed = False
        self._active_role: Role | None = None
        self._developed = False
        self._tested = False
        self._reviewed = False
        self._testing_started = False

    def _usage(self, event: MonitorEvent, owner: str) -> None:
        if owner not in self._roles:
            role = RoleUsage(role=event.role or "intent")
            self._roles[owner] = role
            self.score.roles.append(role)
        usage = self._roles[owner]
        match event.event:
            case "agent.started" | "intent.started":
                usage.calls += 1
                self._active_role = event.role
                if event.role in _DEVELOPERS:
                    self.score.developer = True
                    self._developed = self._tested = self._reviewed = False
                if event.role == Role.TEST_ENGINEER:
                    self._testing_started = True
                    self._tested = self._reviewed = False
                if event.role == Role.CODE_REVIEWER:
                    self._reviewed = False
            case "chain.completed" | "chain.failed":
                usage.last_ms = event.elapsed_ms
                if event.elapsed_ms is not None:
                    usage.chain_ms += event.elapsed_ms
                    usage.timed += 1
            case "turn.started":
                usage.turns += 1
            case "turn.completed":
                # 缓存和推理 Token 是子项，模型与链计时也不能相加。
                if event.input_tokens is None and event.output_tokens is None:
                    return
                tokens = (event.input_tokens or 0) + (event.output_tokens or 0)
                usage.reported += 1
                usage.tokens = (usage.tokens or 0) + tokens
                self.score.tokens = (self.score.tokens or 0) + tokens
                if self.score.returns:
                    self.score.repair_tokens = (self.score.repair_tokens or 0) + tokens

    def _tool(self, event: MonitorEvent, owner: str) -> None:
        key = owner, event.item_id or event.tool or "-"
        previous = self._pending.pop(key, None)
        if previous and (
            event.event == "tool.started"
            or previous.agent_call_id != event.agent_call_id
            or any(
                a and b and a != b
                for a, b in (
                    (previous.tool, event.tool),
                    (previous.tool_name, event.tool_name),
                    (previous.tool_action, event.tool_action),
                )
            )
        ):
            self._tool_pending(previous)
            previous = None
        if event.event == "tool.started":
            self._pending[key] = event
            return
        group = self._tool_usage(event, previous)
        failure = None
        if event.event == "tool.failed" or event.exit_code:
            status: Literal["success", "failed", "pending"] = "failed"
            group.failed += 1
            reason = event.failure_reason or "原因未识别"
            group.reasons[reason] = group.reasons.get(reason, 0) + 1
            failure = (owner, event.tool_action or group.name, reason)
            # 相邻同类失败仅为排查线索，日志没有命令参数，不能认定重复执行。
            if failure == self._last_failure:
                group.repeated += 1
        elif event.event == "tool.completed":
            status = "success"
            group.success += 1
        else:
            status = "pending"
            group.pending += 1
        self._last_failure = failure
        if self._observe_tool is not None:
            self._observe_tool(ToolObservation(group.name, status, event, previous))

    def _tool_usage(self, event: MonitorEvent, previous: MonitorEvent | None) -> ToolUsage:
        name = (
            event.tool_name or (previous.tool_name if previous else None) or event.tool or "未标注"
        )
        if name not in self._tools:
            group = ToolUsage(name=name)
            self._tools[name] = group
            self.score.tools.append(group)
        return self._tools[name]

    def _flush(self, owner: str | None = None) -> None:
        for key in list(self._pending):
            if owner is None or owner == key[0]:
                self._tool_pending(self._pending.pop(key))
        self._last_failure = None

    def _tool_pending(self, event: MonitorEvent) -> None:
        group = self._tool_usage(event, None)
        group.pending += 1
        if self._observe_tool is not None:
            self._observe_tool(ToolObservation(group.name, "pending", event))

    def add(self, event: MonitorEvent) -> None:
        score = self.score
        score.events += 1
        kind = event.event
        owner = event.role.value if event.role else "intent"
        if kind.startswith("tool."):
            self._tool(event, owner)
            return
        if kind.startswith(("turn.", "chain.")) or kind == "codex.started":
            self._flush(owner)
        if kind in (
            "agent.started",
            "intent.started",
            "chain.completed",
            "chain.failed",
            "turn.started",
            "turn.completed",
        ):
            self._usage(event, owner)
        match event.intent:
            case "execution":
                score.intent = "execution"
            case "discussion":
                score.intent = "discussion"
            case "draft":
                score.intent = "draft"
        if kind == "execution.report":
            accepted = event.status == "completed" and event.role == self._active_role
            self._active_role = None
            if event.role in _DEVELOPERS:
                self._developed = accepted
                self._tested = self._reviewed = False
            elif event.role == Role.TEST_ENGINEER:
                self._tested = self._developed and accepted
                self._reviewed = False
            elif event.role == Role.CODE_REVIEWER:
                self._reviewed = self._tested and accepted
        elif kind == "agent.defects":
            score.returns += 1
            self._active_role = None
            self._developed = self._tested = self._reviewed = False
        elif kind == "agent.repair.completed":
            score.repairs += 1
        elif kind in ("request.confirmed", "request.resumed"):
            self._resumed = True
            self._flush()
            score.outcome = "unknown"
            score.elapsed_ms = None
        elif kind in ("request.paused", "request.supplemented"):
            score.outcome = "waiting"
        elif kind == "request.cancelled":
            score.outcome = "cancelled"
        elif kind == "request.finished":
            if score.outcome != "cancelled":
                if event.status == "routed":
                    verified = score.intent == "execution" and score.developer and self._reviewed
                    score.outcome = "verified" if verified else "routed"
                elif event.status in ("error", "failed"):
                    score.outcome = "failed"
                elif event.status in ("blocked", "unavailable", "unsupported"):
                    score.outcome = "blocked"
                elif event.status == "clarify":
                    score.outcome = "waiting"
            # 恢复回执的 elapsed_ms 只覆盖最后一次调用。端到端时间含等待。
            wall_ms = (event.timestamp - score.started).total_seconds() * 1000
            score.elapsed_ms = (
                (wall_ms if wall_ms >= 0 else None) if self._resumed else event.elapsed_ms
            )

    def finish(self) -> RequestScore:
        self._flush()
        score = self.score
        if score.intent == "execution" and score.developer and self._testing_started:
            if score.returns:
                score.first_pass = False
            elif score.outcome == "verified":
                score.first_pass = True
        return score


def measure(
    events: Iterable[MonitorEvent | None],
    *,
    observe_tool: Callable[[ToolObservation], None] | None = None,
) -> tuple[list[RequestScore], int, int]:
    """缺开头的历史片段和格式异常单列，禁止据此覆盖以前已入库的完整结果。"""
    requests: dict[str, _Request] = {}
    fragments: set[str] = set()
    skipped = 0
    for event in events:
        if event is None or event.request_id == "-":
            skipped += 1
            continue
        key = event.request_id
        if event.event == "request.started":
            if key in requests:
                # 同一编号出现两个开始事件时无法安全拼接。
                fragments.add(key)
                continue
            requests[key] = _Request(event, observe_tool)
        if key not in requests:
            fragments.add(key)
        elif key not in fragments:
            requests[key].add(event)
    return (
        [r.finish() for key, r in requests.items() if key not in fragments],
        skipped,
        len(fragments),
    )
