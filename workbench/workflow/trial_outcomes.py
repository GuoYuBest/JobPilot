"""按预登记窗口复算宿主核过原件的试点样本。无读写、自动推广或调度能力。"""

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from statistics import mean, median
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from workbench.agents.pilot_investigation import PilotRunId, _Line

from .intent.work_plan import MAX_REPAIR_ROUNDS

_WEEK_S = 7 * 24 * 60 * 60
_Count = Annotated[int, Field(ge=0, le=2**53 - 1)]


class _Record(BaseModel):
    model_config = ConfigDict(
        frozen=True,
        strict=True,
        extra="forbid",
        revalidate_instances="always",
        hide_input_in_errors=True,
    )


class Stratum(_Record):
    route: Literal["direct", "native"]
    risk: _Line
    kind: _Line
    shared: bool
    budgets_s: tuple[Annotated[int, Field(gt=0)], ...] = Field(min_length=1)


class TrialPlan(_Record):
    """所有时刻都使用 UTC 整秒，左闭右开。"""

    group: Stratum
    baseline_at: _Count
    baseline_end: _Count
    launch_at: _Count
    cutoff: _Count

    @model_validator(mode="after")
    def validate_windows(self) -> Self:
        if not self.baseline_at < self.baseline_end <= self.launch_at <= self.cutoff:
            raise ValueError("批次重叠或截止时刻早于启用")
        return self


class Cost(_Record):
    clarifications: _Count | None = None
    plan_returns: _Count | None = None
    discarded: _Count | None = None
    corrections: _Count | None = None
    waiting_s: _Count | None = None
    development_s: _Count | None = None
    self_check_s: _Count | None = None
    testing_s: _Count | None = None
    review_s: _Count | None = None


class FollowUp(_Record):
    """只填交付后首周的可追踪结果。clear 专指已证实修复且可比复验未复发。"""

    reference: _Line
    defect: bool
    course: Literal["recurrent", "clear", "persistent", "not_applicable", "unknown"]

    @model_validator(mode="after")
    def validate_course(self) -> Self:
        if self.course in ("persistent", "recurrent") and not self.defect:
            raise ValueError("持续或复发与无缺陷相冲突")
        return self


class Probe(_Record):
    """有独立答案的必要项或合法对照，错误分别指漏检或误拒。"""

    reference: _Line
    source: Literal["fixed", "holdout"]
    kind: Literal["required", "legal"]
    error: bool | None
    after_delivery: bool = False


class Observation(_Record):
    task_id: PilotRunId
    reference: _Line | None
    group: Stratum | None
    accepted_at: _Count | None
    pilot: bool | None
    delivered_at: _Count | None = None
    first: Literal["passed", "failed", "blocked", "unreviewed", "unsubmitted", "unknown"] = (
        "unknown"
    )
    repairs: tuple[PilotRunId, ...] | None = None
    candidates: _Count | None = None
    findings: _Count | None = None
    resubmissions: _Count | None = None
    recoveries: _Count | None = None
    cost: Cost = Cost()
    follow_up: FollowUp | None = None
    probes: tuple[Probe, ...] = ()
    violation: Literal["critical", "unauthorized", "misuse"] | None = None

    @model_validator(mode="after")
    def validate_origin(self) -> Self:
        if self.delivered_at is not None:
            if self.accepted_at is not None and self.delivered_at < self.accepted_at:
                raise ValueError("交付早于受理")
            if self.first == "unsubmitted":
                raise ValueError("未提交任务不能已交付")
        elif self.follow_up is not None:
            raise ValueError("未交付任务没有交付后结果")
        if self.violation and not self.reference:
            raise ValueError("已确认的违规须有原件")
        return self


@dataclass(frozen=True, slots=True)
class Rate:
    hits: int
    known: int
    unknown: int

    @property
    def ratio(self) -> float | None:
        return self.hits / self.known if self.known else None


def _rate(values: Iterable[bool | None]) -> Rate:
    counts = Counter(values)
    return Rate(counts[True], counts[True] + counts[False], counts[None])


@dataclass(frozen=True, slots=True)
class Distribution:
    known: int
    unknown: int
    mean: float | None
    median: float | None
    p90: int | None


def _describe(values: Iterable[int | None]) -> Distribution:
    items = tuple(values)
    known = sorted(i for i in items if i is not None)
    n = len(known)
    if not n:
        return Distribution(0, len(items), None, None, None)
    return Distribution(n, len(items) - n, mean(known), median(known), known[n - 1 - n // 10])


@dataclass(frozen=True, slots=True)
class Batch:
    tasks: tuple[Observation, ...]
    first: Rate
    first_counts: dict[str, int]
    repairs: Distribution
    repair_counts: dict[int, int]
    at_limit: int
    unfinished: int
    pending_s: Distribution
    activity: dict[str, Distribution]
    costs: dict[str, Distribution]
    probes: dict[tuple[str, str], Rate]
    defects: Rate
    recurrence: Rate
    persistent: int
    immature: int
    untracked: int


def _summarize(tasks: tuple[Observation, ...], cutoff: int) -> Batch:
    repairs = [len(t.repairs) if t.repairs is not None else None for t in tasks]
    counts = Counter(n for n in repairs if n is not None)
    costs = {key: _describe(getattr(t.cost, key) for t in tasks) for key in Cost.model_fields}
    costs["elapsed_s"] = _describe(
        t.delivered_at - t.accepted_at
        if t.delivered_at is not None and t.accepted_at is not None
        else None
        for t in tasks
    )
    waiting = [
        cutoff - t.accepted_at
        for t in tasks
        if t.delivered_at is None and t.accepted_at is not None
    ]
    mature = {
        t.task_id
        for t in tasks
        if t.delivered_at is not None and cutoff - t.delivered_at >= _WEEK_S
    }
    results = [t.follow_up for t in tasks if t.task_id in mature and t.follow_up]
    probes = {
        (source, kind): _rate(
            p.error if not p.after_delivery or t.task_id in mature and t.follow_up else None
            for t in tasks
            for p in t.probes
            if p.source == source and p.kind == kind
        )
        for source in ("fixed", "holdout")
        for kind in ("required", "legal")
    }
    return Batch(
        tasks=tasks,
        first=_rate(
            t.first == "passed" if t.first in ("passed", "failed") else None for t in tasks
        ),
        first_counts=dict(Counter(t.first for t in tasks)),
        repairs=_describe(repairs),
        repair_counts=dict(counts),
        at_limit=sum(v for k, v in counts.items() if k >= MAX_REPAIR_ROUNDS),
        unfinished=len(waiting),
        pending_s=_describe(waiting),
        activity={
            key: _describe(getattr(t, key) for t in tasks)
            for key in ("candidates", "findings", "resubmissions", "recoveries")
        },
        costs=costs,
        probes=probes,
        defects=_rate(r.defect for r in results),
        recurrence=_rate(
            r.course == "recurrent" if r.course != "unknown" else None
            for r in results
            if r.course not in ("persistent", "not_applicable")
        ),
        persistent=sum(r.course == "persistent" for r in results),
        immature=len(tasks) - len(waiting) - len(mature),
        untracked=len(mature) - len(results),
    )


@dataclass(frozen=True, slots=True)
class Evaluation:
    plan: TrialPlan
    batches: tuple[Batch, ...]
    excluded: dict[str, str]
    decision: Literal["stop", "cost_shift", "insufficient", "manual_review"]


def _locate(plan: TrialPlan, task: Observation) -> int | str:
    at = task.accepted_at
    if at is None or task.group is None or task.pilot is None or task.reference is None:
        return "unknown"
    if task.group != plan.group:
        return "different_group"
    if at > plan.cutoff:
        return "outside"
    if task.delivered_at is not None and task.delivered_at > plan.cutoff:
        raise ValueError("不得以截止后的交付作为观察事实")
    if plan.baseline_at <= at < plan.baseline_end:
        return "wrong_version" if task.pilot else 0
    if plan.launch_at <= at < plan.launch_at + 2 * _WEEK_S:
        return 1 + (at - plan.launch_at) // _WEEK_S if task.pilot else "wrong_version"
    return "outside"


def _increased(before: Distribution, after: Distribution) -> bool:
    if before.unknown or after.unknown:
        return False
    return any(
        a is not None and b is not None and a < b
        for a, b in (
            (before.mean, after.mean),
            (before.median, after.median),
            (before.p90, after.p90),
        )
    )


def _complete(batch: Batch) -> bool:
    return (
        bool(batch.tasks)
        and not (batch.unfinished or batch.immature or batch.untracked)
        and all(
            r.known and not r.unknown
            for r in (batch.first, batch.defects, batch.recurrence, *batch.probes.values())
        )
        and all(d.known and not d.unknown for d in (batch.repairs, *batch.costs.values()))
    )


def evaluate(plan: TrialPlan, tasks: tuple[Observation, ...]) -> Evaluation:
    """仅分组和提示风险。原件真实性、可比性和是否继续由宿主复核。"""
    plan = TrialPlan.model_validate(plan)
    groups: list[list[Observation]] = [[], [], []]
    excluded: dict[str, str] = {}
    seen: set[str] = set()
    stop = False
    for task in tasks:
        task = Observation.model_validate(task)
        keys = [task.task_id, *(task.repairs or ()), *(p.reference for p in task.probes)]
        if task.reference:
            keys.append(task.reference)
        if task.follow_up:
            keys.append(task.follow_up.reference)
        if len(set(keys)) != len(keys) or seen.intersection(keys):
            raise ValueError("原任务、接回调用或原件重复，须先核实")
        seen.update(keys)
        stop |= task.violation is not None
        index = _locate(plan, task)
        if isinstance(index, str):
            excluded[task.task_id] = index
        else:
            groups[index].append(task)
    batches = tuple(_summarize(tuple(g), plan.cutoff) for g in groups)
    base = batches[0]
    if stop:
        return Evaluation(plan, batches, excluded, "stop")
    for later in batches[1:]:
        if (
            not (base.repairs.unknown or later.repairs.unknown)
            and base.repairs.mean is not None
            and later.repairs.mean is not None
            and base.repairs.mean > later.repairs.mean
            and any(_increased(base.costs[k], v) for k, v in later.costs.items())
        ):
            return Evaluation(plan, batches, excluded, "cost_shift")
    if plan.cutoff < plan.launch_at + 2 * _WEEK_S or not all(map(_complete, batches)):
        return Evaluation(plan, batches, excluded, "insufficient")
    return Evaluation(plan, batches, excluded, "manual_review")
