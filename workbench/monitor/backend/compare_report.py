"""以三路逐题记录核对本机辅助诊断卷，仅向监测页公开受限的结果字段。"""

import math
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import ConfigDict, Field

from workbench.evaluation.evidence_report import Audience
from workbench.logger.event_labels import is_model_label
from workbench.tools.file_snapshot import read_snapshot

from .assist_report import _MAX, _ROLES, _Count, _Digest, _Group, _Metric, _Record
from .json_body import parse_unique_json

type _Method = Literal["static", "gemma", "codex"]
type _Outcome = Literal[
    "passed",
    "wrong_primary",
    "missing_link",
    "ambiguous",
    "not_recalled",
    "excerpt_missing",
    "not_filtered",
    "wrong_files",
    "wrong_related",
    "wrong_handoff",
    "related_absent",
    "model_error",
    "unconfirmed",
]
_METHODS: tuple[_Method, ...] = ("static", "gemma", "codex")
# 诊断卷保留留出题的编号空位。读档不依赖当前版本题面，也不加载源码。
_IDS = {
    f"{key}{n:02d}"
    for key, end in zip("ABCDEF", (30, 40, 30, 30, 30, 20), strict=True)
    for n in range(1, end + 1)
} - {
    "B18",
    "B19",
    "B20",
    "B29",
    "B30",
    "B31",
    "B32",
    "B38",
    "B39",
    "B40",
    "D15",
    "D16",
    "D17",
    "D18",
    "E09",
    "E10",
    "E11",
    "E12",
    "F07",
    "F08",
}
_UTC = Annotated[
    str,
    Field(
        pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?\+00:00$"
    ),
]


class _Identity(_Record):
    head: str = Field(pattern=r"^[0-9a-f]{40}$")
    bank_sha256: _Digest
    snapshot: _Digest
    split: Literal["diagnostic"]
    gemma: str
    codex: str
    effort: Literal["low"]


class _CompareGroup(_Group):
    attempted_items: _Count


class _Detail(_Record):
    id: str
    role: Audience | None = Field(default=None, exclude_if=lambda value: value is None)
    static: _Outcome
    gemma: _Outcome
    codex: _Outcome


class CompareReport(_Identity):
    id: str = Field(pattern=r"^compare-[0-9a-f]{32}$")
    timestamp: _UTC
    excluded: list[str]
    methods: dict[_Method, list[_CompareGroup]]
    details: list[_Detail]


class _Cost(_Record):
    calls: _Count
    failures: _Count
    known_tokens: _Count
    usage_reports: _Count
    elapsed_ms: float = Field(ge=0, le=_MAX, allow_inf_nan=False)


class _Total(_Cost):
    cases: _Count
    passed: _Count
    attempted_items: _Count


class _Arm(_Record):
    groups: list[_CompareGroup] = Field(min_length=6, max_length=6)
    total: _Total
    reasons: dict[_Outcome, _Count]


class _Meta(_Identity):
    files: dict[str, _Digest]


class _Archive(_Record):
    excluded: list[str]
    grading_items: _Count
    usage_items: _Count
    exclusion_note: str = ""
    meta: _Meta
    started: _UTC
    finished: _UTC
    methods: dict[_Method, _Arm]


class _Row(_Cost):
    # 辅助的原题号、工具名、备注等不用于页面，也不得透传。
    model_config = ConfigDict(extra="ignore")
    id: str
    job: str | None = None
    method: _Method
    role: Audience | None = None
    passed: bool | None
    outcome: _Outcome
    exact: bool | None
    selected: _Count | None
    required: _Count
    hits: _Count | None
    initial: list[int] | None = None
    final: list[int] | None = None
    ambiguous: int | None = None
    caller: int | None = None
    test: int | None = None
    entered: bool | None = None
    related: bool | None = None
    lines: bool | None = None
    filtered: bool | None = None
    retained: _Count | None = None
    before_chars: _Count | None = None
    saved_chars: _Count | None = None

    def check(self, method: _Method) -> None:
        if self.method != method or self.id not in _IDS:
            raise ValueError("对照题号或方法无效")
        key, number = self.id[0], int(self.id[1:])
        shared = key == "E" and number >= 13
        owner = f"E{number - (number - 13) % 3:02}" if shared else self.id
        if (
            (self.job if self.job is not None else self.id) != owner
            or self.calls > 2
            or max(self.failures, self.usage_reports) > self.calls
            or (self.known_tokens and not self.usage_reports)
            or (method == "static" and self.calls)
            or (owner != self.id and (self.calls or self.elapsed_ms))
        ):
            raise ValueError("调用或共享计量异常")
        retrieval = key == "A" or (key == "B" and number <= 12) or (key == "D" and number <= 6)
        empty = (key == "A" and number >= 27) or (key == "F" and number >= 17)
        targets = {"B11": 2, "B12": 3}.get(self.id, int(not empty))
        if (
            (key == "C" and not 1 <= self.required <= 3)
            or (
                key != "C"
                and self.required != targets
                and not (key == "F" and not empty and self.required == 2)
            )
            or (self.role is None) != (retrieval or key == "C")
        ):
            raise ValueError("目标数或角色与诊断卷不一致")
        if self.outcome == "unconfirmed":
            if any(x is not None for x in (self.passed, self.exact, self.selected, self.hits)):
                raise ValueError("未确认记录不能计分")
            return
        if (
            self.passed != (self.outcome == "passed")
            or self.exact is None
            or (self.passed and not self.exact)
            or self.hits is None
            or self.selected is None
            or self.hits > min(self.required, self.selected)
            or (self.exact and not self.hits == self.required == self.selected)
            or (self.selected > 3 and not (method == "static" and self.id.startswith("C")))
            or any(v not in (0, 1, None) for v in (self.ambiguous, self.caller, self.test))
            or ((self.ambiguous is not None) != (self.id in ("B11", "B12")))
            or any((v is not None) != (key == "D" and retrieval) for v in (self.caller, self.test))
            or (retrieval and any(v is not None for v in (self.entered, self.related, self.lines)))
        ):
            raise ValueError("逐项判分不一致")
        if (
            key in "ABDE"
            and self.required
            and (
                (self.initial is None) != (method == "codex" and retrieval)
                or self.final is None
                or len(self.final) != self.hits
                or any(i > self.selected for i in self.final)
            )
        ):
            raise ValueError("名次记录与命中不一致")
        if retrieval:
            passed = self.exact and 0 not in (self.caller, self.test, self.ambiguous)
        elif key in "BDE":
            if key in "DE" and (
                (self.entered is not None) != self.exact
                or (self.related is not None) != bool(self.entered)
                or (self.lines is not None) != bool(self.related)
            ):
                raise ValueError("关联题阶段分母有误")
            if key == "B" and self.lines is not None and not self.exact:
                raise ValueError("定位失败不应进入摘录")
            passed = bool(self.lines)
        elif key == "C":
            passed = self.exact and bool(self.filtered)
        else:
            passed = self.exact
        if self.passed != passed:
            raise ValueError("通过标志与判分步骤不一致")


def _check_totals(total: _Total | _CompareGroup, rows: list[_Row], scored: list[_Row]) -> None:
    if (
        (total.cases, total.attempted_items, total.passed)
        != (len(scored), len(rows), sum(r.outcome == "passed" for r in scored))
        or any(
            getattr(total, k) != sum(getattr(r, k) for r in rows)
            for k in ("calls", "failures", "usage_reports", "known_tokens")
        )
        or not math.isclose(
            total.elapsed_ms, sum(r.elapsed_ms for r in rows), rel_tol=0, abs_tol=0.004
        )
    ):
        raise ValueError("汇总与逐项计量或判分不一致")


def _check_metrics(group: _CompareGroup, rows: list[_Row]) -> None:
    def fraction(hits: int, total: int) -> _Metric:
        return _Metric(hits=hits, total=total)

    def count(key: str, subset: list[_Row] = rows) -> _Metric:
        values = [getattr(r, key) for r in subset if getattr(r, key) is not None]
        return fraction(sum(values), len(values))

    selected = sum(r.selected or 0 for r in rows)
    hits = sum(r.hits or 0 for r in rows)
    required = sum(r.required for r in rows)
    calculated = dict(
        precision=fraction(hits, selected),
        recall=fraction(hits, required),
        f1=fraction(2 * hits, selected + required),
        exact=count("exact"),
    )
    key = group.key
    ranked = [r for r in rows if r.required]
    if key in "ABDE":
        for stage in ("initial", "final"):
            ranks = [getattr(r, stage) for r in ranked]
            if any(v is None for v in ranks):
                if stage == "final":
                    raise ValueError("缺少终选排名")
                continue
            if any(
                v != sorted(set(v)) or (v and v[0] < 1) or len(v) > r.required
                for r, v in zip(ranked, ranks, strict=True)
            ):
                raise ValueError("排名记录无效")
            calculated[stage + "5"] = fraction(sum(i <= 5 for v in ranks for i in v), required)
        if (
            not ranked
            or group.mrr is None
            or calculated["final5"] != calculated["recall"]
            or not math.isclose(
                group.mrr, sum(1 / r.final[0] if r.final else 0 for r in ranked) / len(ranked)
            )
        ):
            raise ValueError("终选名次与计分不一致")
    elif "mrr" in group.model_fields_set:
        raise ValueError("无排名题型")
    if key in "AF":
        calculated["empty"] = count("passed", [r for r in rows if not r.required])
    if key == "F":
        calculated["supplement"] = count("passed", ranked)
    elif key == "C":
        if any(
            r.retained is None
            or r.before_chars is None
            or r.saved_chars is None
            or r.filtered is None
            or r.filtered != (r.saved_chars >= 1000)
            or (not r.filtered and (r.saved_chars or r.retained != r.required))
            or not r.before_chars
            or r.retained < (r.hits or 0)
            or r.retained > r.required
            or r.saved_chars > r.before_chars
            for r in rows
        ):
            raise ValueError("长搜索计量不完整")
        calculated.update(
            filtered=count("filtered"),
            retained=fraction(sum(r.retained or 0 for r in rows), required),
            chars=fraction(
                sum(r.saved_chars or 0 for r in rows), sum(r.before_chars or 0 for r in rows)
            ),
        )
    elif key == "B":
        calculated.update(ambiguous=count("ambiguous"), lines=count("lines"))
    elif key in "DE":
        calculated.update(
            primary=count("exact"),
            entered=count("entered"),
            related=count("related"),
            lines=count("lines"),
        )
        if key == "D":
            calculated.update(caller=count("caller"), test=count("test"))
        else:
            for role in _ROLES:
                calculated[role] = count("passed", [r for r in rows if r.role == role])
    if calculated != group.metrics:
        raise ValueError("指标与逐项记录不一致")


def _read_arm(
    path: Path, method: _Method, arm: _Arm, excluded: set[str], limit: int
) -> dict[str, _Row]:
    lines = read_snapshot(path / f"{method}.jsonl", limit).decode("utf-8-sig").splitlines()
    if len(lines) != len(_IDS):
        raise ValueError("诊断卷不完整")
    records: dict[str, _Row] = {}
    for line in lines:
        row = _Row.model_validate(parse_unique_json(line))
        row.check(method)
        if row.id in records or (row.outcome == "unconfirmed" and row.id not in excluded):
            raise ValueError("重复或未确认的计分项")
        records[row.id] = row
    rows = list(records.values())
    scored = [r for r in rows if r.id not in excluded]
    _check_totals(arm.total, rows, scored)
    if arm.reasons != dict(Counter(r.outcome for r in scored)):
        raise ValueError("逐题结果与原因汇总不一致")
    for key, group in zip("ABCDEF", arm.groups, strict=True):
        if key != group.key or not group.cases:
            raise ValueError("组序有误或无共同计分项")
        subset = [r for r in scored if r.id[0] == key]
        _check_totals(group, [r for r in rows if r.id[0] == key], subset)
        _check_metrics(group, subset)
    return records


def read_comparison(path: Path, data: object, limit: int) -> CompareReport:
    """固定读取三种方法的逐题快照，按编号核对，不把原始记录或任意文案送给浏览器。"""
    archive = _Archive.model_validate(data)
    excluded = set(archive.excluded)
    meta = archive.meta
    if (
        not is_model_label("gemma.requested", meta.gemma, "requested")
        or not is_model_label("codex.requested", meta.codex, "configured")
        or datetime.fromisoformat(archive.finished) < datetime.fromisoformat(archive.started)
        or archive.methods.keys() != set(_METHODS)
        or not excluded <= _IDS
        or len(excluded) != len(archive.excluded)
        or archive.usage_items != len(_IDS)
        or archive.grading_items != len(_IDS - excluded)
    ):
        raise ValueError("辅助对照身份或范围异常")
    arms = [_read_arm(path, m, archive.methods[m], excluded, limit) for m in _METHODS]
    details = []
    for key in sorted(_IDS):
        static, gemma, codex = (arm[key] for arm in arms)
        if (key in excluded) != any(arm[key].outcome == "unconfirmed" for arm in arms):
            raise ValueError("排除项与未确认范围不符")
        if len({(arm[key].role, arm[key].required) for arm in arms}) != 1:
            raise ValueError("各路题目或角色不一致")
        details.append(
            _Detail(
                id=key,
                role=gemma.role,
                static=static.outcome,
                gemma=gemma.outcome,
                codex=codex.outcome,
            )
        )
    return CompareReport(
        id=path.name,
        timestamp=archive.finished,
        excluded=sorted(excluded),
        methods={m: archive.methods[m].groups for m in _METHODS},
        details=details,
        **meta.model_dump(exclude={"files"}),
    )
