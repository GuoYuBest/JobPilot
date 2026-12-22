"""用白名单事件核对原任务的执行证据。无报表、统计或数据库写入。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from workbench.agents import Role
from workbench.logger import AgentCallId

from .intent.work_plan import DEVELOPERS

if TYPE_CHECKING:
    from workbench.monitor.backend.monitor_events import MonitorEvent

    from .intent.task_state import TaskState

_ROLES = DEVELOPERS | {Role.TEST_ENGINEER, Role.CODE_REVIEWER}
_ROLE_EVENTS = frozenset(("agent.started", "execution.report", "agent.defects"))

type _Call = tuple[Role, AgentCallId]
type _Receipt = tuple[_Call, str]


@dataclass(slots=True)
class DeliveryMonitor:
    """记录同一原请求的生命周期和已配对角色回执。"""

    _started: bool = False
    _authorized: bool = False
    _malformed: bool = False
    _finished: bool = False
    _calls: set[_Call] = field(default_factory=set)
    _receipts: list[_Receipt] = field(default_factory=list)

    def add(self, event: MonitorEvent) -> None:
        kind = event.event
        is_role_event = event.role is not None and event.role in _ROLES and kind in _ROLE_EVENTS
        if kind == "request.started":
            if self._started:
                self._malformed = True
            self._started = True
            self._authorized = event.authorized is True
        if not self._started:
            if is_role_event or kind in ("request.resumed", "request.finished"):
                self._malformed = True
            return
        if kind == "request.resumed":
            self._authorized = event.authorized is True
            self._finished = False
        elif kind in (
            "request.confirmed",
            "request.paused",
            "request.supplemented",
            "request.cancelled",
            "request.tracking.failed",
            "request.failed",
        ):
            self._authorized = self._finished = False
        elif kind == "request.finished":
            self._finished = (
                self._authorized and event.status == "routed" and event.intent == "execution"
            )
        elif event.role is not None and is_role_event:
            self._finished = False
            if event.agent_call_id is None or not self._authorized:
                self._malformed = True
                return
            call = (event.role, event.agent_call_id)
            if kind == "agent.started":
                if call in self._calls:
                    self._malformed = True
                self._calls.add(call)
            elif call not in self._calls:
                self._malformed = True
            else:
                status = "defects" if kind == "agent.defects" else event.status
                if status is None:
                    self._malformed = True
                else:
                    self._receipts.append((call, status))

    def matches(self, state: TaskState) -> bool:
        """只接受当前快照按调度顺序保存的全部开发、独测、审查与修复回执。"""
        if self._malformed or not self._finished:
            return False
        runs = state.receipt_runs()
        if not runs or any(run.agent_call_id is None for run in runs):
            return False
        expected = [
            ((run.role, run.agent_call_id), report.status)
            for run, (_, report) in zip(runs, state.saved_reports(), strict=True)
        ]
        expected_calls = {call for call, _ in expected}
        return self._calls == expected_calls and self._receipts == expected
