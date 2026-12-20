"""按原请求和角色回执汇总 Gemma 代码辅助，不从历史静态检索推断调用。"""

from collections import Counter, deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from statistics import fmean

from pydantic import BaseModel

from backend.config import read_model_preferences
from workbench.agents import Role
from workbench.logger.retrieval_metrics import SKIP_EVENTS, SkipReason, Stage

from .event_feed import iter_history
from .gemma_reports import GemmaReports, p95, read_gemma_reports
from .monitor_events import _MESSAGES, MonitorEvent

GEMMA_PATH = "/api/gemma"
_MAX_SAFE_INTEGER = 2**53 - 1
_STAGES: dict[str, Stage] = {
    "retrieval.keywords": "keywords",
    "retrieval.locate": "locate",
    "retrieval.filter": "filter",
}
_RESULTS = {
    "retrieval.code_selected",
    "retrieval.code_failed",
    "retrieval.code_empty",
    "retrieval.search_selected",
    "retrieval.search_kept",
    "retrieval.search_failed",
    "retrieval.search_unavailable",
    "retrieval.delivered",
    "retrieval.reread",
}


class StageUsage(BaseModel):
    stage: Stage
    calls: int
    failures: int
    known_tokens: int
    usage_reports: int
    mean_ms: float | None
    p95_ms: float | None


@dataclass
class _Usage:
    times: list[float] = field(default_factory=list)
    failures: int = 0
    tokens: int = 0
    reports: int = 0

    def snapshot(self, stage: Stage) -> StageUsage:
        return StageUsage(
            stage=stage,
            calls=len(self.times),
            failures=self.failures,
            known_tokens=self.tokens,
            usage_reports=self.reports,
            mean_ms=fmean(self.times) if self.times else None,
            p95_ms=p95(self.times),
        )


class RecentEvent(BaseModel):
    timestamp: datetime
    request_id: str
    event: str
    message: str
    role: Role | None
    elapsed_ms: float | None
    tokens: int | None


class GemmaRuntime(BaseModel):
    requests: int
    participated: int
    skipped: int
    skips: dict[SkipReason, int]
    legacy_selected: int
    legacy_failed: int
    legacy_empty: int
    static_events: int
    gemma_requests: int
    selected: int
    kept: int
    failed: int
    unavailable: int
    measured: int
    before_tokens: int
    after_tokens: int
    rereads: int
    reread_tokens: int
    stages: list[StageUsage]
    recent: list[RecentEvent]


class GemmaDashboard(BaseModel):
    generated_at: datetime
    enabled: bool
    model: str | None
    runtime: GemmaRuntime
    offline: GemmaReports


def _recent(row: MonitorEvent) -> RecentEvent:
    attempt = row.event in _STAGES
    return RecentEvent(
        timestamp=row.timestamp,
        request_id=row.request_id,
        event=row.event,
        message=_MESSAGES[row.event] + ("失败" if attempt and row.status == "failed" else ""),
        role=row.role,
        elapsed_ms=row.elapsed_ms,
        tokens=row.gemma_tokens if attempt else None,
    )


def read_runtime(directory: Path) -> GemmaRuntime:
    """只配对仍有前置记录的回显。日志轮转丢失的部分不能计作零耗时或已送达。"""
    return summarize_runtime(iter_history(directory))


def summarize_runtime(
    events: Iterable[MonitorEvent | None], *, trial_request: str | None = None
) -> GemmaRuntime:
    """评测的启用状态来自该轮配置，通过已绑定的唯一请求与普通日志隔离。"""
    requests = {trial_request} if trial_request else set()
    participated: set[str] = set()
    usage = {stage: _Usage() for stage in _STAGES.values()}
    counts: Counter[str] = Counter()
    skips: Counter[SkipReason] = Counter()
    recent: deque[RecentEvent] = deque(maxlen=30)
    pending: set[tuple[str, Role | None, str | None]] = set()
    delivered: set[tuple[str, Role | None, str | None]] = set()
    skipped = before = after = reread = known_tokens = 0
    for row in events:
        if row is None:
            skipped += 1
            continue
        request = row.request_id
        if request == "-" or (trial_request and request != trial_request):
            continue
        event = row.event
        if event == "retrieval.enabled":
            requests.add(request)
            continue
        if event in ("retrieval.static", "gemma.requested"):
            counts[event] += 1
            continue
        if reason := SKIP_EVENTS.get(event):
            if request in requests:
                skips[reason] += 1
            continue
        if stage := _STAGES.get(event):
            if request not in requests:
                continue
            # 前端还会跨阶段相加，单条事件合法不保证合计能精确表示。
            if (
                row.status not in ("completed", "failed")
                or row.elapsed_ms is None
                or known_tokens + (row.gemma_tokens or 0) > _MAX_SAFE_INTEGER
            ):
                skipped += 1
                continue
            participated.add(request)
            value = usage[stage]
            value.times.append(row.elapsed_ms)
            value.failures += int(row.status == "failed")
            if row.gemma_tokens is not None:
                known_tokens += row.gemma_tokens
                value.tokens += row.gemma_tokens
                value.reports += 1
        elif event in _RESULTS:
            key = (request, row.role, row.agent_call_id)
            if event == "retrieval.search_selected":
                pending.add(key)
                delivered.discard(key)
            elif event == "retrieval.delivered":
                if (
                    key not in pending
                    or row.before_tokens is None
                    or row.after_tokens is None
                    or row.before_tokens <= row.after_tokens
                ):
                    continue
                pending.remove(key)
                if before + row.before_tokens > _MAX_SAFE_INTEGER:
                    skipped += 1
                    continue
                delivered.add(key)
                before += row.before_tokens
                after += row.after_tokens
            elif event == "retrieval.reread":
                if key not in delivered or row.after_tokens is None:
                    continue
                delivered.remove(key)
                if reread + row.after_tokens > _MAX_SAFE_INTEGER:
                    skipped += 1
                    continue
                reread += row.after_tokens
            counts[event] += 1
        else:
            continue
        recent.appendleft(_recent(row))
    return GemmaRuntime(
        requests=len(requests),
        participated=len(participated),
        skipped=skipped,
        skips=dict(skips),
        legacy_selected=counts["retrieval.code_selected"],
        legacy_failed=counts["retrieval.code_failed"],
        legacy_empty=counts["retrieval.code_empty"],
        static_events=counts["retrieval.static"],
        gemma_requests=counts["gemma.requested"],
        selected=counts["retrieval.search_selected"],
        kept=counts["retrieval.search_kept"],
        failed=counts["retrieval.search_failed"],
        unavailable=counts["retrieval.search_unavailable"],
        measured=counts["retrieval.delivered"],
        before_tokens=before,
        after_tokens=after,
        rereads=counts["retrieval.reread"],
        reread_tokens=reread,
        stages=[value.snapshot(stage) for stage, value in usage.items()],
        recent=list(recent),
    )


def read_gemma_dashboard(directory: Path, reports: Path) -> GemmaDashboard:
    preferences = read_model_preferences()
    return GemmaDashboard(
        generated_at=datetime.now(UTC),
        enabled=preferences.gemma_stages.has_retrieval and preferences.agent_provider == "codex",
        model=preferences.retrieval_override or preferences.assistant_model,
        runtime=read_runtime(directory),
        offline=read_gemma_reports(reports),
    )
