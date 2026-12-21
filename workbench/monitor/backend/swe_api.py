"""只读本机已发布的 SWE 评测，页面不能指定文件或启动执行。"""

import hashlib
import logging
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal, NamedTuple, Self

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from workbench.agents import Role
from workbench.evaluation.gp_actions import GP_ACTION_NAMES
from workbench.evaluation.gp_diagnostics import LimitDiagnostics
from workbench.evaluation.trial_metrics import AssistUsage, TrialMetrics
from workbench.knowledge.trial import RagAssist
from workbench.logger.command_labels import is_command_action
from workbench.logger.swe_tools import (
    SUBTYPE_STAGES,
    StageName,
    Timing,
    ToolKind,
    ToolStage,
    ToolStatus,
    response_stage,
)
from workbench.tools.file_snapshot import read_snapshot
from workbench.workflow.task_store import TASK_ID_PATTERN

from .json_body import parse_unique_json

SWE_PATH = "/api/swe"
SWE_HISTORY_PATH = "/api/swe/history"
REPORT_NAME = "swe-latest.json"
ROUND_ID = re.compile(r"swe-[a-z0-9-]{1,70}")
ARCHIVE_PREFIX = "swe-history-"
_REPORT_BYTES = 4 * 1024 * 1024
_HISTORY_BYTES = 16 * 1024 * 1024
_logger = logging.getLogger("uvicorn.monitor")
_Id = Annotated[str, Field(pattern="^[A-Za-z0-9-]{1,80}$")]
_Commit = Annotated[str, Field(pattern="^[0-9a-f]{40}$")]
_Digest = Annotated[str, Field(pattern="^[0-9a-f]{64}$")]
_Count = Annotated[int, Field(ge=0, le=2**53 - 1)]
_Milliseconds = Annotated[float, Field(ge=0, le=2**53 - 1, allow_inf_nan=False)]
_GP_PHASES = {
    "direct": ("direct",),
    "intent": ("intent",),
    "project_manager": ("document", "breakdown"),
    "backend_developer": ("task", "repair"),
    "test_engineer": ("test",),
    "code_reviewer": ("review",),
}


class _Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class _Usage(_Record):
    stage: StageName
    elapsed_ms: _Count
    input_tokens: _Count
    cached_input_tokens: _Count
    output_tokens: _Count

    @model_validator(mode="after")
    def _validate_input(self) -> Self:
        if self.cached_input_tokens > self.input_tokens:
            raise ValueError("缓存输入超过总输入")
        return self


class Stage(_Usage):
    responses: int = Field(ge=1, le=2**53 - 1)


class ToolCounts(_Record):
    """按调用去重。同一次调用可以覆盖多个类别。"""

    total: _Count
    search: _Count
    read: _Count
    edit: _Count
    verify: _Count
    other: _Count

    @model_validator(mode="after")
    def _validate_counts(self) -> Self:
        counts = (self.search, self.read, self.edit, self.verify, self.other)
        if not max(counts) <= self.total <= sum(counts):
            raise ValueError("工具分类计数与调用总数不符")
        return self


class _Call(_Record):
    role: str

    @field_validator("role")
    @classmethod
    def _validate_role(cls, value: str) -> str:
        if value not in (*Role, "direct", "intent", "warmup", "unknown"):
            raise ValueError("调用角色无效")
        return value


class ToolDetail(_Record):
    """单个工具的固定标签和计量，不接收原始命令、参数或返回内容。"""

    kind: ToolKind
    stages: list[ToolStage] = Field(min_length=1, max_length=5)
    actions: list[str] = Field(max_length=3)
    subtypes: list[str] | None = Field(
        default=None, min_length=1, max_length=len(SUBTYPE_STAGES), exclude_if=lambda v: v is None
    )
    status: ToolStatus
    elapsed_ms: _Count | None
    timing: Timing | None
    output_bytes: _Count | None
    output_chars: _Count | None
    estimated_tokens: _Count | None

    @model_validator(mode="after")
    def _validate_detail(self) -> Self:
        if len(set(self.stages)) != len(self.stages):
            raise ValueError("工具分类重复")
        if self.subtypes is not None and (
            len(set(self.subtypes)) != len(self.subtypes)
            or {SUBTYPE_STAGES.get(value) for value in self.subtypes} != set(self.stages)
        ):
            raise ValueError("工具子类重复、未知或与分类不符")
        if self.actions and (
            self.kind != "commandExecution"
            or len(set(self.actions)) != len(self.actions)
            or any(
                "、" in action or not is_command_action(action.partition(" ")[0], action)
                for action in self.actions
            )
        ):
            raise ValueError("工具操作标签无效")
        if (self.elapsed_ms is None) != (self.timing is None):
            raise ValueError("工具耗时和计时来源不符")
        size, chars, tokens = self.output_bytes, self.output_chars, self.estimated_tokens
        if size is None and chars is None and tokens is None:
            return self
        if size is None or chars is None or tokens is None:
            raise ValueError("工具输出计量不完整")
        if not chars <= size <= 4 * chars or (chars == 0) != (tokens == 0):
            raise ValueError("工具输出大小与估算用量不符")
        return self


class ToolResponse(_Usage):
    tools: list[ToolDetail] = Field(max_length=256)

    @model_validator(mode="after")
    def _validate_stage(self) -> Self:
        stages = {stage for tool in self.tools for stage in tool.stages}
        if self.stage != response_stage(stages):
            raise ValueError("响应阶段与工具分类不符")
        return self


class ToolTurn(_Call):
    responses: list[ToolResponse] = Field(min_length=1, max_length=1024)


class CacheCall(_Call):
    responses: int = Field(ge=1, le=2**53 - 1)
    first_elapsed_ms: _Count
    first_input_tokens: _Count
    first_cached_input_tokens: _Count
    input_tokens: _Count
    cached_input_tokens: _Count
    cache_write_input_tokens: _Count | None
    prompt_chars: _Count | None
    prefix_chars: _Count | None
    repeated_chars: _Count | None

    def matches_turn(self, turn: ToolTurn) -> bool:
        first = turn.responses[0]
        return (
            self.role == turn.role
            and self.responses == len(turn.responses)
            and self.first_elapsed_ms == first.elapsed_ms
            and self.first_input_tokens == first.input_tokens
            and self.first_cached_input_tokens == first.cached_input_tokens
            and self.input_tokens == sum(row.input_tokens for row in turn.responses)
            and self.cached_input_tokens == sum(row.cached_input_tokens for row in turn.responses)
        )

    @model_validator(mode="after")
    def _validate_call(self) -> Self:
        later = self.input_tokens - self.first_input_tokens
        if (
            not 0 <= self.cached_input_tokens - self.first_cached_input_tokens <= later
            or self.first_cached_input_tokens > self.first_input_tokens
            or (self.responses == 1 and later)
            or (self.cache_write_input_tokens or 0) > self.input_tokens
        ):
            raise ValueError("角色缓存用量不符")
        if self.prompt_chars is None:
            if self.prefix_chars is not None or self.repeated_chars is not None:
                raise ValueError("缺少提示词长度")
        elif (
            self.prefix_chars is None
            or self.prefix_chars > self.prompt_chars
            or self.repeated_chars is None
            or self.repeated_chars > self.prompt_chars
        ):
            raise ValueError("提示词长度不符")
        return self


def _sum_known(values: Iterable[int | None]) -> int | None:
    total = None
    for value in values:
        if value is None:
            return None
        total = (total or 0) + value
    return total


class GpPhase(_Record):
    role: str
    phase: str | None
    responses: _Count | None
    tools: _Count | None
    elapsed_ms: _Milliseconds | None
    input_tokens: _Count | None
    output_tokens: _Count | None
    cached_input_tokens: _Count | None

    @model_validator(mode="after")
    def _validate_phase(self) -> Self:
        allowed = _GP_PHASES.get(self.role)
        if not allowed or (self.phase is not None and self.phase not in allowed):
            raise ValueError("GP 角色与阶段不符")
        if self.cached_input_tokens is not None and (
            self.input_tokens is None or self.cached_input_tokens > self.input_tokens
        ):
            raise ValueError("GP 缓存输入与阶段用量不符")
        return self


class GpAction(_Record):
    name: str
    calls: int = Field(ge=1, le=2**53 - 1)
    failed: _Count
    elapsed_ms: _Milliseconds

    @model_validator(mode="after")
    def _validate_action(self) -> Self:
        if self.name not in GP_ACTION_NAMES or self.failed > self.calls:
            raise ValueError("GP 工具名称或失败次数无效")
        return self


class GpDetails(_Record):
    model: str = Field(pattern=r"\S", max_length=160)
    assisted: bool
    phases: list[GpPhase] = Field(max_length=64)
    diagnostics: LimitDiagnostics | None = None
    repair_rounds: _Count | None = None
    actions: list[GpAction] | None = Field(default=None, max_length=len(GP_ACTION_NAMES))

    @model_validator(mode="after")
    def _validate_details(self) -> Self:
        data = self.diagnostics
        if (
            data
            and not self.assisted
            and (data.developer_padding_fixes is not None or data.tester_padding_fixes is not None)
        ):
            raise ValueError("GP 辅助标记与修正记录不符")
        if self.actions is not None and (
            len({a.name for a in self.actions}) != len(self.actions)
            or sum(a.calls for a in self.actions) != _sum_known(p.tools for p in self.phases)
        ):
            raise ValueError("GP 工具操作重复或与阶段计数不符")
        return self

    def check_side(self, case_id: str, is_direct: bool) -> None:
        if any((p.role == "direct") != is_direct for p in self.phases):
            raise ValueError("GP 阶段与作答入口不符")
        if is_direct and (
            len(self.phases) > 1 or self.actions is not None or self.repair_rounds is not None
        ):
            raise ValueError("GP 直连只允许一次调用且无工作台记录")
        if (is_direct or case_id != "GP-002") and (self.assisted or self.diagnostics is not None):
            raise ValueError("协作诊断和辅助仅适用于 GP-002 工作台")


type _RoleMatch = Literal["same", "different", "unknown"]


class TokenComparison(_Record):
    """同题两个工作台样本。工具返回估算与 Codex 整轮实测分别计量。"""

    baseline_id: _Id
    role_match: _RoleMatch
    replaced_tokens: _Count | None
    baseline_read_tokens: _Count | None
    current_read_tokens: _Count | None
    net_tokens: int | None
    baseline_total: _Count | None
    current_total: _Count | None
    savings_rate: float | None


type _Comparison = TokenComparison | Literal["no_baseline", "incomplete"]


class GemmaAssist(_Record):
    mode: Literal["static", "gemma_code", "other"]
    policy: Literal["fixed", "runtime"]
    usage: AssistUsage | None
    comparison: _Comparison | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def check_skips(self) -> Self:
        if self.usage and self.usage.skips is not None and self.policy != "runtime":
            raise ValueError("固定评测不统计跳过原因")
        return self


class Outcome(_Record):
    rag_learning: bool = Field(default=False, exclude_if=lambda value: not value)
    status: Literal["resolved", "unresolved", "error", "blocked"]
    elapsed_ms: _Count
    input_tokens: _Count | None
    output_tokens: _Count | None
    fixed: _Count | None
    retained: _Count | None
    reason: str = Field(pattern=r"\S", max_length=400)
    request_id: Annotated[str, Field(pattern=f"^{TASK_ID_PATTERN}$")] | None
    stages: list[Stage] | None = Field(
        default=None, min_length=1, max_length=7, exclude_if=lambda v: v is None
    )
    cache_calls: list[CacheCall] | None = Field(
        default=None, min_length=1, max_length=64, exclude_if=lambda v: v is None
    )
    tool_counts: ToolCounts | None = Field(default=None, exclude_if=lambda v: v is None)
    tool_trace: list[ToolTurn] | None = Field(
        default=None, min_length=1, max_length=64, exclude_if=lambda v: v is None
    )
    gp: GpDetails | None = Field(default=None, exclude_if=lambda v: v is None)
    gemma_assist: GemmaAssist | None = Field(default=None, exclude_if=lambda v: v is None)
    rag_assist: RagAssist | None = Field(default=None, exclude_if=lambda v: v is None)

    @field_validator("gemma_assist", "rag_assist", mode="before")
    @classmethod
    def _reject_assistance(cls, value: object) -> None:
        raise ValueError("辅助指标只能由宿主从对应作答归档补入")

    @model_validator(mode="after")
    def _validate_gp(self) -> Self:
        if not self.gp or not self.gp.phases:
            return self
        phases = self.gp.phases
        # 单个阶段带小数，全程按整毫秒取整。响应分类与角色阶段各自对账。
        if (
            sum(p.elapsed_ms or 0 for p in phases) > self.elapsed_ms + 1
            or _sum_known(p.input_tokens for p in phases) != self.input_tokens
            or _sum_known(p.output_tokens for p in phases) != self.output_tokens
        ):
            raise ValueError("GP 阶段与整题用量不符")
        if self.stages:
            responses = _sum_known(p.responses for p in phases)
            cached = _sum_known(p.cached_input_tokens for p in phases)
            tools = _sum_known(p.tools for p in phases)
            if (
                (responses is not None and responses != sum(s.responses for s in self.stages))
                or (
                    cached is not None and cached != sum(s.cached_input_tokens for s in self.stages)
                )
                or (tools is not None and self.tool_counts and tools != self.tool_counts.total)
            ):
                raise ValueError("GP 角色阶段与响应分类不符")
        return self

    @model_validator(mode="after")
    def _validate_stages(self) -> Self:
        rows = self.stages
        if self.tool_counts is not None and rows is None:
            raise ValueError("工具调用计数缺少阶段用量")
        if rows is not None and (
            len({r.stage for r in rows}) != len(rows)
            or sum(r.elapsed_ms for r in rows) > self.elapsed_ms
            or sum(r.input_tokens for r in rows) != self.input_tokens
            or sum(r.output_tokens for r in rows) != self.output_tokens
        ):
            raise ValueError("分阶段用量与本题不符")
        calls = self.cache_calls
        if calls:
            if (
                not rows
                or sum(c.input_tokens for c in calls) != self.input_tokens
                or sum(c.responses for c in calls) != sum(r.responses for r in rows)
                or sum(c.first_elapsed_ms for c in calls) > sum(r.elapsed_ms for r in rows)
                or sum(c.cached_input_tokens for c in calls)
                != sum(r.cached_input_tokens for r in rows)
            ):
                raise ValueError("缓存用量与阶段不符")
            longest = 0
            for call in calls:
                if (
                    (call.prompt_chars is None) != (calls[0].prompt_chars is None)
                    or (call.prefix_chars or 0) > longest
                    or (not longest and call.repeated_chars)
                ):
                    raise ValueError("跨调用字符计量不符")
                longest = max(longest, call.prompt_chars or 0)
        return self

    @model_validator(mode="after")
    def _validate_trace(self) -> Self:
        trace = self.tool_trace
        if trace is None:
            return self
        if not self.stages or not self.tool_counts:
            raise ValueError("工具明细缺少阶段或工具计数")
        if self.cache_calls and (
            len(trace) != len(self.cache_calls)
            or any(
                not call.matches_turn(turn)
                for call, turn in zip(self.cache_calls, trace, strict=True)
            )
        ):
            raise ValueError("工具明细与缓存调用顺序或用量不符")
        responses = [response for turn in trace for response in turn.responses]
        if len(responses) > 2048 or sum(len(r.tools) for r in responses) > 2048:
            raise ValueError("工具或响应明细过多")
        grouped: defaultdict[StageName, list[ToolResponse]] = defaultdict(list)
        counts: Counter[str] = Counter()
        for response in responses:
            grouped[response.stage].append(response)
            counts["total"] += len(response.tools)
            for tool in response.tools:
                counts.update(tool.stages)
        if set(grouped) != {s.stage for s in self.stages}:
            raise ValueError("工具明细与阶段不符")
        for stage in self.stages:
            rows = grouped[stage.stage]
            if (
                len(rows) != stage.responses
                or sum(r.elapsed_ms for r in rows) != stage.elapsed_ms
                or sum(r.input_tokens for r in rows) != stage.input_tokens
                or sum(r.cached_input_tokens for r in rows) != stage.cached_input_tokens
                or sum(r.output_tokens for r in rows) != stage.output_tokens
            ):
                raise ValueError("工具明细与阶段用量不符")
        if counts != Counter(self.tool_counts.model_dump()):
            raise ValueError("工具明细与工具分类计数不符")
        return self


class SweCase(_Record):
    id: _Id
    title: str = Field(pattern=r"\S", max_length=120)
    requirement: str = Field(pattern=r"\S", max_length=4000)
    base: _Commit
    reference: _Commit | _Digest
    materials: _Digest | None = Field(default=None, exclude_if=lambda v: v is None)
    red: int = Field(ge=1, le=2**53 - 1)
    green: int = Field(ge=1, le=2**53 - 1)
    direct: Outcome | None
    platform: Outcome | None

    @model_validator(mode="after")
    def _validate_results(self) -> Self:
        is_gp = self.id in ("GP-001", "GP-002")
        if self.id.upper().startswith("GP-") and not is_gp:
            raise ValueError("GP 题号无效")
        if is_gp and self.direct is None and self.platform is None:
            raise ValueError("GP 缺少作答记录")
        if is_gp != (self.materials is not None) or is_gp != (len(self.reference) == 64):
            raise ValueError("评测材料和参考版本与题号不符")
        for is_direct, result in ((True, self.direct), (False, self.platform)):
            if result is None:
                continue
            if is_gp != (result.gp is not None):
                raise ValueError("GP 题号与作答明细不符")
            if result.rag_learning and (is_direct or not re.fullmatch(r"JP-[0-9]{3}", self.id)):
                raise ValueError("学习实验仅限 JP 工作台")
            if result.gp:
                result.gp.check_side(self.id, is_direct)
                if (is_direct and result.request_id is not None) or (
                    not is_direct
                    and result.status in ("resolved", "unresolved")
                    and not result.request_id
                ):
                    raise ValueError("GP 请求编号与作答入口不符")
            for calls in (result.cache_calls, result.tool_trace):
                if any((call.role == "direct") != is_direct for call in calls or ()):
                    raise ValueError("调用角色与作答入口不符")
            if (result.fixed is not None and result.fixed > self.red) or (
                result.retained is not None and result.retained > self.green
            ):
                raise ValueError("通过数超过用例数")
            if result.status in ("resolved", "unresolved"):
                if result.fixed is None or result.retained is None:
                    raise ValueError("缺少验收或回归结果")
                passed = result.fixed == self.red and result.retained == self.green
                if passed != (result.status == "resolved"):
                    raise ValueError("解决状态与测试结果不符")
        return self


class SweReport(_Record):
    version: int = Field(ge=1, le=1)
    id: _Id
    created: str = Field(pattern=r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|\+00:00)$")
    model: str = Field(pattern=r"\S", max_length=160)
    cases: list[SweCase] = Field(min_length=1, max_length=100)

    @field_validator("created")
    @classmethod
    def _valid_time(cls, value: str) -> str:
        datetime.fromisoformat(value)
        return value

    @model_validator(mode="after")
    def _unique_cases(self) -> Self:
        if len({case.id for case in self.cases}) != len(self.cases):
            raise ValueError("评测题号重复")
        if self.id.lower().startswith("swe-gp-") or any(c.materials for c in self.cases):
            match = re.fullmatch(r"swe-(gp-00[12])-[a-z0-9-]{1,48}", self.id)
            if not match or len(self.cases) != 1 or self.cases[0].id != match[1].upper():
                raise ValueError("GP 轮次必须只包含同编号的一题")
        return self


class SweSnapshot(_Record):
    report: SweReport | None


class SweHistory(_Record):
    reports: list[SweReport]
    skipped: _Count


def load_report(path: Path, max_bytes: int = _REPORT_BYTES) -> SweReport:
    raw = read_snapshot(path, min(_REPORT_BYTES, max_bytes))
    return SweReport.model_validate(parse_unique_json(raw.decode("utf-8-sig")))


def _with_cache_baseline(
    directory: Path, report: SweReport, budget: int = 128 * 1024
) -> tuple[SweReport, int]:
    """旧轮次可选的离线计量补充。只接收绑定原报告的数字，不能替换原成绩。"""
    outcomes = [
        result
        for case in report.cases
        for result in (case.direct, case.platform)
        if result and result.stages
    ]
    if not outcomes or any(result.cache_calls for result in outcomes) or budget <= 0:
        return report, 0
    key = hashlib.sha256(report.model_dump_json().encode()).hexdigest()
    size = 0
    try:
        path = directory / f"swe-cache-{key}.json"
        expected = path.lstat().st_size
        if expected > min(budget, 128 * 1024):
            raise ValueError("缓存基线超过读取额度")
        size = expected
        raw = read_snapshot(path, size)
        groups = parse_unique_json(raw.decode("utf-8-sig"))
        if not isinstance(groups, list) or len(groups) != len(outcomes) or not all(groups):
            raise ValueError("缓存基线不匹配")
        data = report.model_dump()
        rows = [case[arm] for case in data["cases"] for arm in ("direct", "platform")]
        for row, calls in zip((r for r in rows if r and r.get("stages")), groups, strict=True):
            row["cache_calls"] = calls
        return SweReport.model_validate(data), size
    except FileNotFoundError:
        return report, size
    except (OSError, ValueError, RuntimeError) as error:
        _logger.warning("旧轮次缓存基线未载入 | type=%s", type(error).__name__)
        return report, size


def read_swe(directory: Path) -> SweSnapshot:
    try:
        report, _ = _with_cache_baseline(directory, load_report(directory / REPORT_NAME))
        return SweSnapshot(report=report)
    except FileNotFoundError:
        return SweSnapshot(report=None)
    except (OSError, ValueError, RuntimeError) as error:
        _logger.error("代码评测报告不可用 | type=%s", type(error).__name__)
        raise HTTPException(503, "无法核实本机代码评测报告，请检查后刷新。") from None


def read_swe_history(directory: Path) -> SweHistory:
    """只枚举宿主指定的日志目录。优先读取最新快照，单个坏文件不影响其余轮次。"""
    skipped = 0
    files: list[tuple[bool, int, Path, int]] = []
    try:
        if directory.resolve() != directory.absolute():
            raise OSError("历史记录目录不能经过链接")
        for path in directory.iterdir():
            is_latest = path.name == REPORT_NAME
            if not is_latest and not (
                path.name.startswith(ARCHIVE_PREFIX)
                and path.suffix == ".json"
                and ROUND_ID.fullmatch(path.stem.removeprefix(ARCHIVE_PREFIX))
            ):
                continue
            try:
                info = path.lstat()
                files.append((is_latest, info.st_mtime_ns, path, info.st_size))
            except OSError:
                skipped += 1
    except FileNotFoundError:
        return SweHistory(reports=[], skipped=0)
    except (OSError, RuntimeError) as error:
        _logger.error("代码评测历史目录不可用 | type=%s", type(error).__name__)
        raise HTTPException(503, "无法读取本机代码评测历史。") from None

    by_id: dict[str, SweReport] = {}
    remaining = _HISTORY_BYTES
    for is_latest, _, path, size in sorted(files, reverse=True):
        round_id = path.stem.removeprefix(ARCHIVE_PREFIX)
        if not is_latest and round_id in by_id:
            continue
        if size > min(remaining, _REPORT_BYTES):
            skipped += 1
            continue
        remaining -= size
        try:
            report = load_report(path, size)
            if not is_latest and report.id != round_id:
                raise ValueError("历史记录编号不符")
            by_id[report.id] = report
        except (OSError, ValueError, RuntimeError):
            skipped += 1
    if skipped:
        _logger.warning("代码评测历史未载入 | count=%d", skipped)
    reports = sorted(
        by_id.values(), key=lambda r: (datetime.fromisoformat(r.created), r.id), reverse=True
    )
    for i, report in enumerate(reports):
        reports[i], used = _with_cache_baseline(directory, report, remaining)
        remaining -= used
    return SweHistory(reports=reports, skipped=skipped)


class _Trial(NamedTuple):
    report: SweReport
    case: SweCase
    side: Outcome
    metrics: TrialMetrics


def _load_trials(reports: Iterable[SweReport], root: Path) -> Iterator[_Trial]:
    remaining = 128
    for report in reports:
        if not ROUND_ID.fullmatch(report.id):
            continue
        # 发布者只在模型标识中标记实际策略的工作台题号。
        runtime = set[str]()
        if report.model.startswith("runtime["):
            prefix, separator, _ = report.model.partition("] / base=")
            if not separator:
                continue
            runtime.update(prefix.removeprefix("runtime[").split(","))
        for case in report.cases:
            side = case.platform
            if (
                not side
                or not side.request_id
                or side.gp
                or not re.fullmatch(r"JP-[0-9]{3}", case.id)
            ):
                continue
            if not remaining:
                return
            remaining -= 1
            try:
                record = TrialMetrics.load(
                    root / report.id, case.id, side.request_id, max_bytes=128 * 1024
                )
            except (OSError, ValueError, RuntimeError, RecursionError):
                continue
            if record is None or (case.id in runtime) != (record.conditions.policy == "runtime"):
                continue
            if side.rag_learning != bool(record.conditions.rag_methods):
                continue
            yield _Trial(report, case, side, record)


def _matches_baseline(base: _Trial, current: _Trial) -> bool:
    # 对齐题目与宿主配置，实际执行的角色和档位另外披露。
    if (
        base.metrics.conditions.mode != "standard"
        or base.side.status != "resolved"
        or base.report.id == current.report.id
        or base.side.request_id == current.side.request_id
        or datetime.fromisoformat(base.report.created)
        >= datetime.fromisoformat(current.report.created)
        or base.report.model != current.report.model
        or not base.metrics.build
        or base.metrics.build != current.metrics.build
    ):
        return False
    question = base.case.model_dump(exclude={"direct", "platform"})
    settings = base.metrics.conditions.model_dump(exclude={"mode"})
    return question == current.case.model_dump(
        exclude={"direct", "platform"}
    ) and settings == current.metrics.conditions.model_dump(exclude={"mode"})


def _safe_tokens(value: int | None) -> int | None:
    return value if value is not None and abs(value) <= 2**53 - 1 else None


def _estimate_returns(side: Outcome) -> tuple[int | None, int | None]:
    """按调用归类。搜索兼读整笔计入搜索，不能拆开的其他组合保留缺测。"""
    if not side.tool_trace:
        return None, None
    search: list[int | None] = []
    reads: list[int | None] = []
    eligible = {
        "file_search",
        "text_search",
        "directory",
        "file_read",
        "source",
        "document",
        "config",
    }
    responses = (r for turn in side.tool_trace for r in turn.responses)
    for response in responses:
        for tool in response.tools:
            if not {"search", "read"}.intersection(tool.stages):
                continue
            kinds = set(tool.subtypes or ())
            if kinds and kinds <= {"git_read", "path_check"}:
                continue
            amounts = search if "search" in tool.stages else reads
            amounts.append(tool.estimated_tokens if kinds and kinds <= eligible else None)
    # 完整轨迹中无该类调用才记零。单次计量缺失则保留未知。
    return _safe_tokens(_sum_known(search or [0])), _safe_tokens(_sum_known(reads or [0]))


def _compare_roles(base: TrialMetrics, current: TrialMetrics) -> _RoleMatch:
    profiles = [
        [(r.role, r.phase, r.model, r.effort) for r in record.runs] for record in (base, current)
    ]
    if not all(profiles) or any(not all(row) for profile in profiles for row in profile):
        return "unknown"
    return "same" if profiles[0] == profiles[1] else "different"


def _compare_tokens(current: _Trial, trials: list[_Trial]) -> _Comparison:
    usage = current.metrics.gemma_usage
    counts = current.side.tool_counts
    if (
        current.side.status != "resolved"
        or not usage
        or not usage.code_selected
        or not counts
        or counts.search
    ):
        return "incomplete"
    base = max(
        (t for t in trials if _matches_baseline(t, current)),
        key=lambda t: (datetime.fromisoformat(t.report.created), t.report.id),
        default=None,
    )
    if not base:
        return "no_baseline"

    replaced, before = _estimate_returns(base.side)
    _, after = _estimate_returns(current.side)
    net = None
    if replaced is not None and before is not None and after is not None:
        net = _safe_tokens(replaced + before - after)
    total = _safe_tokens(_sum_known((base.side.input_tokens, base.side.output_tokens)))
    actual = _safe_tokens(_sum_known((current.side.input_tokens, current.side.output_tokens)))
    return TokenComparison(
        baseline_id=base.report.id,
        role_match=_compare_roles(base.metrics, current.metrics),
        replaced_tokens=replaced,
        baseline_read_tokens=before,
        current_read_tokens=after,
        net_tokens=net,
        baseline_total=total,
        current_total=actual,
        savings_rate=(total - actual) / total if total and actual is not None else None,
    )


def attach_assistance(reports: Iterable[SweReport], root: Path) -> None:
    """仅修饰已校验的 API 副本，保留原始报告与缓存基线的哈希。总读取上限 16 MiB。"""
    trials = list(_load_trials(reports, root))
    for trial in trials:
        record = trial.metrics
        trial.side.rag_assist = record.rag_assist(trial.case.base, trial.case.reference)
        mode: Literal["static", "gemma_code", "other"] = "other"
        if record.conditions.retrieval == "static":
            mode = "static"
        elif record.conditions.retrieval == "gemma_code":
            mode = "gemma_code"
        trial.side.gemma_assist = GemmaAssist(
            mode=mode,
            policy=record.conditions.policy,
            usage=record.gemma_usage,
            comparison=(
                _compare_tokens(trial, trials)
                if not trial.side.rag_learning
                and record.case == "JP-001"
                and record.conditions.mode == "gemma_only"
                else None
            ),
        )
