"""项目经理建议分工，宿主只解析档位和已核验的位置编号。"""

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.config import REASONING_EFFORTS, ReasoningEffort
from workbench.agents import Role
from workbench.agents.role_agents import RolePhase
from workbench.logger import AgentCallId
from workbench.logger.workflow_progress import MAX_TASKS
from workbench.models.role_thread import NativeThreadUsage
from workbench.tools.continuation import ReadFollowup
from workbench.tools.execution_evidence import VerificationEvidence
from workbench.tools.tool_cache import ReadQuality, ReadRecovery, ReadStats, ToolTimings

from .execution_report import Evidence

_CONFIG = ConfigDict(
    strict=True, frozen=True, extra="forbid", hide_input_in_errors=True, str_strip_whitespace=True
)


class Assignment(BaseModel):
    model_config = _CONFIG
    task_id: int = Field(ge=0, le=MAX_TASKS)
    effort: ReasoningEffort
    locations: tuple[Annotated[int, Field(ge=1, le=3)], ...] = Field(max_length=3)

    @model_validator(mode="after")
    def validate_locations(self) -> Self:
        if len(set(self.locations)) != len(self.locations):
            raise ValueError("定位编号重复")
        return self


class DispatchPlan(BaseModel):
    model_config = _CONFIG
    difficulty: Literal["L1", "L2", "L3", "L4"]
    risk: Literal["low", "medium", "high"]
    reason: Evidence = Field(min_length=1, max_length=512)
    strategy: Literal["single", "serial", "parallel"]
    assignments: tuple[Assignment, ...] = Field(min_length=1, max_length=MAX_TASKS + 1)

    def assignment(self, number: int | None) -> Assignment:
        return next(item for item in self.assignments if item.task_id == (number or 0))

    def requested_effort(self, number: int | None, repairs: int = 0) -> str:
        """风险设下限，仅本项已确认的缺陷批次逐级提高要求。最终上限由模型配置决定。"""
        base = max(
            REASONING_EFFORTS.index(self.assignment(number).effort),
            REASONING_EFFORTS.index(self.risk),
        )
        return REASONING_EFFORTS[min(base + repairs, len(REASONING_EFFORTS) - 1)]


class RoleThreadReceipt(BaseModel):
    """由工作台宿主保存的续接凭据，仅用于原任务的角色调用。"""

    model_config = _CONFIG
    thread_id: str = Field(pattern=r"^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$")
    authority: str = Field(pattern=r"^[a-f0-9]{64}$")
    usage: NativeThreadUsage | None = None
    register_frontend_check: bool = Field(default=False, exclude_if=lambda value: not value)


class DispatchRun(BaseModel):
    """仅记录宿主观测值。未知值不计作零，也不影响执行授权。"""

    model_config = _CONFIG
    role: Role
    phase: RolePhase
    task_id: int | None
    model: str | None
    effort: str | None
    escalated: bool
    context_chars: int | None
    reused_reads: int | None
    eligible_reads: int | None
    agent_call_id: AgentCallId | None = Field(default=None, exclude_if=lambda value: value is None)
    read_stats: ReadStats | None = Field(default=None, exclude_if=lambda value: value is None)
    read_quality: ReadQuality | None = Field(default=None, exclude_if=lambda value: value is None)
    read_recovery: ReadRecovery | None = Field(default=None, exclude_if=lambda value: value is None)
    read_followup: ReadFollowup | None = Field(default=None, exclude_if=lambda value: value is None)
    tool_timings: ToolTimings | None = Field(default=None, exclude_if=lambda value: value is None)
    standard_tools: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    proof: VerificationEvidence | None = Field(default=None, exclude_if=lambda value: value is None)
    role_thread: RoleThreadReceipt | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def check_source(self) -> Self:
        if (self.standard_tools is True) != (self.proof is not None):
            raise ValueError("标准工具调用和执行证据不一致")
        stats = self.read_stats
        if stats is not None:
            total = (
                stats.full
                + stats.partial
                + stats.cold
                + stats.changed
                + stats.uncovered
                + stats.failed
            )
            if total == 0 or total != self.eligible_reads or stats.full != self.reused_reads:
                raise ValueError("只读缓存明细与角色搜读计数不一致")
        if self.read_quality is not None and (
            stats is None
            or self.eligible_reads is None
            or not 0 < self.read_quality.observed <= self.eligible_reads - stats.failed
        ):
            raise ValueError("搜读质量计数超出有效返回范围")
        if self.read_followup is not None and (
            not self.read_recovery
            or not self.read_recovery.opened
            or self.read_followup.resumed > self.read_recovery.continued
            or self.read_followup.confirmed > self.read_recovery.opened
            or sum(self.read_followup.model_dump(exclude={"confirmed"}).values())
            != self.read_recovery.opened
        ):
            raise ValueError("后续搜读计数与续读编号数不符")
        if recovery := self.read_recovery:
            quality = self.read_quality
            segments = recovery.file + recovery.batch + recovery.search + recovery.line
            if (
                not stats
                or recovery.continuations - recovery.continued > stats.failed
                or recovery.continued > (quality.observed if quality else 0)
                or recovery.retruncated > (quality.truncated if quality else 0)
                or (not quality and (recovery.body_chars or not recovery.continuations))
                or (recovery.repeated_chars and not (quality and quality.repeated))
                or (not (quality and quality.truncated) and (segments or recovery.original_chars))
                or (recovery.opened and not (quality and (quality.truncated or recovery.continued)))
                or bool(segments) != bool(recovery.original_chars)
                or (quality and segments > 8 * quality.truncated)
            ):
                raise ValueError("续读统计超出角色搜读范围")
        return self

    @classmethod
    def from_metrics(
        cls,
        role: Role,
        phase: RolePhase,
        number: int | None,
        metrics: dict[str, object],
        before: tuple[int, int] | None,
        after: tuple[int, int] | None,
        previous: str | None,
        proof: VerificationEvidence | None = None,
        read_stats: ReadStats | None = None,
        tool_timings: ToolTimings | None = None,
        read_quality: ReadQuality | None = None,
        read_recovery: ReadRecovery | None = None,
        read_followup: ReadFollowup | None = None,
        agent_call_id: AgentCallId | None = None,
        role_thread: RoleThreadReceipt | None = None,
    ) -> Self:
        model, effort, chars = (metrics.get(key) for key in ("model", "effort", "context_chars"))
        return cls(
            role=role,
            agent_call_id=agent_call_id,
            role_thread=role_thread,
            standard_tools=proof is not None,
            proof=proof,
            read_stats=read_stats,
            read_quality=read_quality,
            read_recovery=read_recovery,
            read_followup=read_followup,
            tool_timings=tool_timings,
            phase=phase,
            task_id=number,
            model=model if isinstance(model, str) else None,
            effort=effort if isinstance(effort, str) else None,
            escalated=phase == "repair"
            and previous is not None
            and previous in REASONING_EFFORTS
            and isinstance(effort, str)
            and effort in REASONING_EFFORTS
            and REASONING_EFFORTS.index(effort) > REASONING_EFFORTS.index(previous),
            context_chars=chars if type(chars) is int else None,
            reused_reads=after[0] - before[0] if before and after else None,
            eligible_reads=after[1] - before[1] if before and after else None,
        )
