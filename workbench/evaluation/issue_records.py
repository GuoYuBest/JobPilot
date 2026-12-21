"""工作台 JP 评测复盘记录。无训练入口，筛选决定与来源证据分开保存。"""

from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from workbench.monitor.backend.swe_api import ROUND_ID
from workbench.workflow.task_store import TASK_ID_PATTERN

type Decision = Literal["pending", "keep", "dismiss"]
type Result = Literal["pending", "resolved", "unresolved", "error", "blocked"]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)


class Observation(_Record):
    event: str
    timestamp: AwareDatetime
    role: str | None = None
    phase: str | None = None
    agent_call_id: str | None = None
    item_id: str | None = None
    tool: str | None = None
    reason: str | None = None
    status: str | None = None
    after_tokens: int | None = None


class Finding(_Record):
    source: Literal["review", "test", "repair", "failure"]
    message: str
    task_id: int | None = None
    evidence: str | None = None
    locations: tuple[str, ...] = ()
    batch: int | None = None


class Timeline(_Record):
    events: tuple[Observation, ...] = ()
    findings: tuple[Finding, ...] = ()
    gaps: tuple[str, ...] = ()


class IssueCase(_Record):
    request_id: str = Field(pattern=f"^{TASK_ID_PATTERN}$")
    round_id: str = Field(pattern=f"^{ROUND_ID.pattern}$")
    case: str = Field(pattern=r"^JP-00[1-5]$")
    revision: int = Field(ge=0)
    build: str | None
    mode: str
    force_gemma: bool
    task_status: str
    stop_reason: str | None
    result: Result
    fixed: int | None
    retained: int | None
    patch_sha256: str | None
    timeline: Timeline
