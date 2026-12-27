"""只读统计的版本化归档，不依赖任务恢复格式。"""

import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from backend.config import get_development_settings
from workbench.agents import ROUTABLE_ROLES
from workbench.knowledge.trial import Observation, RagAssist, Trial, describe, knowledge_version
from workbench.logger import AgentCallId
from workbench.logger.retrieval_metrics import Decision, SkipReason, Stage
from workbench.monitor.backend.gemma_api import summarize_runtime
from workbench.monitor.backend.json_body import parse_unique_json
from workbench.monitor.backend.monitor_events import MonitorEvent
from workbench.tools.continuation import ReadFollowup
from workbench.tools.evidence_scope import DENIALS
from workbench.tools.file_snapshot import read_snapshot
from workbench.tools.read_metrics import ReadRequests, SourceCoverage
from workbench.tools.tool_cache import ReadOverlap, ReadQuality, ReadRecovery, ToolTimings
from workbench.workflow.entry import development_build_id

from .material_usage import MaterialUsage, measure_materials
from .swe_dataset import TASKS

type Mode = Literal["standard", "fork", "warm", "code_map", "resume", "gemma_only"]


class _Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class RoleMetrics(_Record):
    agent_call_id: AgentCallId | None = Field(default=None, exclude_if=lambda value: value is None)
    role: str
    phase: str
    model: str | None
    effort: str | None
    read_quality: ReadQuality | None
    read_recovery: ReadRecovery | None
    read_followup: ReadFollowup | None
    tool_timings: ToolTimings | None

    @model_validator(mode="after")
    def check_counts(self) -> Self:
        if self.read_quality and not self.read_quality.observed:
            raise ValueError("无搜读样本")
        if follow := self.read_followup:
            recovery = self.read_recovery
            if (
                not recovery
                or not recovery.opened
                or follow.confirmed > recovery.opened
                or follow.resumed > recovery.continued
                or sum(follow.model_dump(exclude={"confirmed"}).values()) != recovery.opened
            ):
                raise ValueError("续读计数不符")
        return self


class Conditions(_Record):
    rag_methods: list[Annotated[str, Field(pattern=r"^K[0-9]{2}$")]] | None = Field(
        default=None, min_length=1, max_length=64, exclude_if=lambda value: value is None
    )
    rag: str | None = Field(
        default=None, pattern=r"^(off|[a-f0-9]{64})$", exclude_if=lambda value: value is None
    )
    policy: Literal["fixed", "runtime"]
    mode: Mode
    force_gemma: bool = Field(default=False, exclude_if=lambda value: not value)
    standard_tools: bool
    retrieval: str
    settings_digest: str = Field(pattern=r"^[a-f0-9]{64}$")

    @property
    def supports_materials(self) -> bool:
        return (
            self.policy == "runtime"
            and self.mode in ("standard", "gemma_only")
            and self.standard_tools
            and self.retrieval == "gemma_code"
        )

    @classmethod
    def capture(cls, mode: Mode, runtime: bool, *, force_gemma: bool = False) -> Self:
        settings = get_development_settings()
        keys = {"agent_provider", "timeout_seconds", "context"}
        if runtime:
            keys.update(("role_model", "intent_model", "reasoning"))
            if settings.project_retrieval == "gemma_code":
                keys.add("gemma_stages")
        raw = settings.model_dump_json(include=keys)
        return cls(
            policy="runtime" if runtime else "fixed",
            mode=mode,
            force_gemma=force_gemma,
            standard_tools=settings.standard_tools,
            retrieval=settings.project_retrieval,
            settings_digest=hashlib.sha256(raw.encode()).hexdigest(),
        )


_MAX = 2**53 - 1
_Count = Annotated[int, Field(ge=0, le=_MAX)]


class AssistStage(_Record):
    stage: Stage
    calls: _Count
    failures: _Count
    known_tokens: _Count
    usage_reports: _Count
    elapsed_ms: float = Field(ge=0, le=_MAX, allow_inf_nan=False)

    @model_validator(mode="after")
    def check_stage(self) -> Self:
        if (
            max(self.failures, self.usage_reports) > self.calls
            or (not self.usage_reports and self.known_tokens)
            or (not self.calls and self.elapsed_ms)
        ):
            raise ValueError("辅助模型阶段用量不一致")
        return self


class AssistUsage(_Record):
    stages: list[AssistStage] = Field(min_length=3, max_length=3)
    code_selected: _Count
    measured: _Count
    before_tokens: _Count
    after_tokens: _Count
    rereads: _Count
    reread_tokens: _Count
    skips: dict[SkipReason, Annotated[int, Field(gt=0, le=_MAX)]] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def check_usage(self) -> Self:
        success = {s.stage: s.calls - s.failures for s in self.stages}
        if (
            sum((self.skips or {}).values()) > _MAX
            or len(success) != 3
            or sum(s.calls for s in self.stages) > _MAX
            or sum(s.known_tokens for s in self.stages) > _MAX
            or sum(s.elapsed_ms for s in self.stages) > _MAX
            or self.code_selected > success["keywords"] + success["locate"]
            or self.measured > success["filter"]
            or self.rereads > self.measured
            or (not self.rereads and self.reread_tokens)
            or (not self.measured and (self.before_tokens or self.after_tokens))
            or self.before_tokens - self.after_tokens < self.measured
        ):
            raise ValueError("代码辅助结果与用量不一致")
        return self


def _complete_trial(events: list[MonitorEvent], request_id: str) -> bool:
    """仅接受完整新作答，禁止关联续答、断裂或跨请求的事件。"""
    return not (
        not events
        or events[0].event != "request.started"
        or events[-1].event != "request.finished"
        or any(e.request_id != request_id for e in events)
        or any(
            e.event
            in {
                "request.started",
                "request.finished",
                "request.paused",
                "request.resumed",
                "retrieval.enabled",
            }
            for e in events[1:-1]
        )
    )


def trial_materials(
    events: list[MonitorEvent], request_id: str, build: str | None
) -> MaterialUsage | None:
    if not _complete_trial(events, request_id) or not build or events[0].build_id != build:
        return None
    try:
        return measure_materials(events)
    except ValueError:
        return None


def trial_usage(
    events: list[MonitorEvent], request_id: str, attempts: list[Decision], *, runtime: bool = False
) -> AssistUsage | None:
    """完整新作答才发布。续答、日志断裂、跨请求或重复调用回执不能拼出新成绩。"""
    if not _complete_trial(events, request_id):
        return None
    counts = Counter(e.event for e in events)
    if any(
        e.event in {"retrieval.search_selected", "retrieval.delivered", "retrieval.reread"}
        and not e.agent_call_id
        for e in events
    ):
        return None
    summary = summarize_runtime(events, trial_request=request_id)
    recorded: Counter[Decision] = Counter({(request_id, s.stage): s.calls for s in summary.stages})
    recorded.update({(request_id, reason): count for reason, count in summary.skips.items()})
    if (
        summary.skipped
        or (not runtime and summary.skips)
        or Counter(attempts) != recorded
        or summary.measured != counts["retrieval.delivered"]
        or summary.rereads != counts["retrieval.reread"]
    ):
        return None
    try:
        return AssistUsage(
            stages=[
                AssistStage(
                    stage=s.stage,
                    calls=s.calls,
                    failures=s.failures,
                    known_tokens=s.known_tokens,
                    usage_reports=s.usage_reports,
                    elapsed_ms=(s.mean_ms or 0) * s.calls,
                )
                for s in summary.stages
            ],
            skips=summary.skips if runtime else None,
            code_selected=summary.legacy_selected,
            measured=summary.measured,
            before_tokens=summary.before_tokens,
            after_tokens=summary.after_tokens,
            rereads=summary.rereads,
            reread_tokens=summary.reread_tokens,
        )
    except ValueError:
        return None


class RagUsage(_Record):
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    entries: list[Observation] = Field(max_length=64)


class TrialMetrics(_Record):
    version: Literal[1]
    round_id: str
    case: str
    arm: Literal["platform"]
    request_id: str | None
    build: str | None = Field(pattern=r"^[a-f0-9]{16}$")
    conditions: Conditions
    runs: list[RoleMetrics]
    rag_usage: RagUsage | None = Field(default=None, exclude_if=lambda value: value is None)
    intervals: ReadOverlap | None = None
    read_requests: dict[str, ReadRequests] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    source_coverage: dict[str, SourceCoverage] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    gemma_usage: AssistUsage | None = Field(default=None, exclude_if=lambda value: value is None)
    material_usage: MaterialUsage | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    evidence_denials: dict[str, dict[str, Annotated[int, Field(gt=0, le=_MAX)]]] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @field_validator("rag_usage", mode="before")
    @classmethod
    def _read_rag(cls, value: object) -> RagUsage | None:
        try:
            return RagUsage.model_validate(value)
        except ValidationError:
            # 附加计量损坏时保留独立的角色和 Gemma 统计。
            return None

    def _rag_digest(
        self, entries: list[Observation], request: str, base: str, reference: str
    ) -> str:
        payload = [
            self.round_id,
            self.case,
            self.arm,
            request,
            self.build,
            base,
            reference,
            self.conditions.model_dump(),
            [entry.model_dump() for entry in entries],
        ]
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()

    def record_rag(self, trial: Trial, request: str, base: str, reference: str) -> None:
        if trial.reliable and trial.request in (None, request) and len(trial.entries) <= 64:
            self.rag_usage = RagUsage(
                digest=self._rag_digest(trial.entries, request, base, reference),
                entries=trial.entries,
            )

    def rag_assist(self, base: str, reference: str) -> RagAssist | None:
        version = self.conditions.rag
        if version is None:
            return None
        if version == "off":
            return RagAssist(status="off", version=None, entries=[]) if not self.rag_usage else None
        unknown = RagAssist(status="unavailable", version=version, entries=[])
        usage = self.rag_usage
        if (
            not usage
            or not self.request_id
            or not self.build
            or self.conditions.policy != "runtime"
            or self.conditions.mode not in ("standard", "gemma_only")
            or usage.digest != self._rag_digest(usage.entries, self.request_id, base, reference)
        ):
            return unknown
        calls = [
            (run.agent_call_id, run.role, run.phase)
            for run in self.runs
            if run.role in ("backend_developer", "frontend_developer")
            and run.phase in ("task", "repair")
        ]
        if len({call[0] for call in calls}) != len(calls) or calls != [
            (entry.call_id, entry.role, entry.phase) for entry in usage.entries
        ]:
            return unknown
        try:
            methods = self.conditions.rag_methods
            if version != knowledge_version(methods):
                return unknown
            entries = [describe(entry, methods) for entry in usage.entries]
        except ValueError:
            return unknown
        return RagAssist(status="recorded", version=version, entries=entries)

    @model_validator(mode="after")
    def check_assistance(self) -> Self:
        if self.conditions.rag_methods is not None and (
            self.conditions.rag in (None, "off")
            or self.conditions.policy != "runtime"
            or self.conditions.mode not in ("standard", "gemma_only")
        ):
            raise ValueError("学习实验与运行条件不符")
        if self.material_usage is not None and (
            not self.request_id or not self.build or not self.conditions.supports_materials
        ):
            raise ValueError("材料签收统计缺少对应的工作台实际策略作答")
        exclusive = self.conditions.mode == "gemma_only"
        if self.conditions.force_gemma and not exclusive:
            raise ValueError("强制触发仅限 Gemma 独占定位")
        if exclusive and (
            not any(task.id == self.case and task.workbench_layout for task in TASKS)
            or self.conditions.policy != "runtime"
            or not self.conditions.standard_tools
            or self.conditions.retrieval != "gemma_code"
        ):
            raise ValueError("Gemma 独占定位与评测条件不一致")
        if self.evidence_denials is not None and (
            not exclusive
            or not self.request_id
            or not self.evidence_denials.keys() <= {role.value for role in ROUTABLE_ROLES}
            or any(
                not counts or not counts.keys() <= DENIALS
                for counts in self.evidence_denials.values()
            )
        ):
            raise ValueError("补读拒绝原因与评测不一致")
        if self.read_requests is not None and (
            not self.read_requests
            or self.conditions.mode == "resume"
            or not self.conditions.standard_tools
            or not self.request_id
            or not self.read_requests.keys() <= {role.value for role in ROUTABLE_ROLES}
        ):
            raise ValueError("搜读统计缺少对应的工作台作答")
        if self.source_coverage is not None:
            if (
                not self.source_coverage
                or not self.request_id
                or (not exclusive and self.case != "JP-001")
                or self.conditions.policy != "runtime"
                or self.conditions.mode not in ("standard", "gemma_only")
                or not self.conditions.standard_tools
                or not self.source_coverage.keys() <= {role.value for role in ROUTABLE_ROLES}
            ):
                raise ValueError("首轮源码统计缺少对应的实际策略作答")
            for role, counts in self.source_coverage.items():
                profile = (self.read_requests or {}).get(role)
                if sum(counts.requests.values()) > (
                    sum(profile.selectors.values()) if profile else 0
                ):
                    raise ValueError("首轮源码关联的读取项超出实际请求")
        if self.gemma_usage is not None and (
            self.conditions.retrieval != "gemma_code"
            or self.conditions.mode == "resume"
            or (self.conditions.policy != "runtime" and self.gemma_usage.skips is not None)
            or not self.request_id
        ):
            raise ValueError("辅助统计缺少对应的完整作答")
        return self

    @classmethod
    def start(
        cls, folder: Path, case: str, mode: Mode, runtime: bool, *, force_gemma: bool = False
    ) -> Self:
        return cls(
            version=1,
            round_id=folder.name,
            case=case,
            arm="platform",
            request_id=None,
            build=development_build_id(),
            conditions=Conditions.capture(mode, runtime, force_gemma=force_gemma),
            runs=[],
        )

    @classmethod
    def load(
        cls, folder: Path, case: str, rid: str | None, *, max_bytes: int = 1024**2
    ) -> Self | None:
        dest = folder / f"{case}-platform"
        resumed = (dest / "continuation").exists()
        if resumed:
            dest /= "continuation"
        try:
            raw = read_snapshot(dest / "metrics.json", min(max_bytes, 1024**2))
        except FileNotFoundError:
            return None
        record = cls.model_validate(parse_unique_json(raw.decode("utf8")))
        if resumed != (record.conditions.mode == "resume") or (
            record.round_id,
            record.case,
            record.request_id,
        ) != (folder.name, case, rid):
            raise ValueError("归档统计与轮次或请求不符")
        return record
