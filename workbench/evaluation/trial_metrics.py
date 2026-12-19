"""只读统计的版本化归档，不依赖任务恢复格式。"""

import hashlib
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.config import get_development_settings
from workbench.monitor.backend.json_body import parse_unique_json
from workbench.tools.continuation import ReadFollowup
from workbench.tools.file_snapshot import read_snapshot
from workbench.tools.tool_cache import ReadOverlap, ReadQuality, ReadRecovery, ToolTimings
from workbench.workflow.entry import development_build_id

type Mode = Literal["standard", "fork", "warm", "code_map", "resume"]


class _Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class RoleMetrics(_Record):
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
    policy: Literal["fixed", "runtime"]
    mode: Mode
    standard_tools: bool
    retrieval: str
    settings_digest: str = Field(pattern=r"^[a-f0-9]{64}$")

    @classmethod
    def capture(cls, mode: Mode, runtime: bool) -> Self:
        settings = get_development_settings()
        keys = {"agent_provider", "timeout_seconds", "context"}
        if runtime:
            keys.update(("role_model", "intent_model", "reasoning"))
        raw = settings.model_dump_json(include=keys)
        return cls(
            policy="runtime" if runtime else "fixed",
            mode=mode,
            standard_tools=settings.standard_tools,
            retrieval=settings.project_retrieval,
            settings_digest=hashlib.sha256(raw.encode()).hexdigest(),
        )


class TrialMetrics(_Record):
    version: Literal[1]
    round_id: str
    case: str
    arm: Literal["platform"]
    request_id: str | None
    build: str | None = Field(pattern=r"^[a-f0-9]{16}$")
    conditions: Conditions
    runs: list[RoleMetrics]
    intervals: ReadOverlap | None = None

    @classmethod
    def start(cls, folder: Path, case: str, mode: Mode, runtime: bool) -> Self:
        return cls(
            version=1,
            round_id=folder.name,
            case=case,
            arm="platform",
            request_id=None,
            build=development_build_id(),
            conditions=Conditions.capture(mode, runtime),
            runs=[],
        )

    @classmethod
    def load(cls, folder: Path, case: str, rid: str | None) -> Self | None:
        dest = folder / f"{case}-platform"
        if (dest / "continuation").exists():
            dest /= "continuation"
        try:
            raw = read_snapshot(dest / "metrics.json", 1024**2)
        except FileNotFoundError:
            return None
        record = cls.model_validate(parse_unique_json(raw.decode("utf8")))
        if (record.round_id, record.case, record.request_id) != (folder.name, case, rid):
            raise ValueError("归档统计与轮次或请求不符")
        return record
