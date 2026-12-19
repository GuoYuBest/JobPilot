"""只读核对本机 Gemma 对照记录。页面只获得聚合指标和受限标识。"""

import math
import os
import re
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from workbench.evaluation.code_eval import _summary
from workbench.evaluation.retrieval_eval import snapshot_digest
from workbench.logger.event_labels import is_model_label
from workbench.tools.file_snapshot import read_snapshot
from workbench.tools.retrieval_scope import is_public_source

from .json_body import parse_unique_json

_ROUND = re.compile(r"(retrieval|search-delivery)-[0-9a-f]{32}")
_REPORT_BYTES = 1024**2
_MAX_REPORTS = 64
_MAX_ENTRIES = 4096
_Count = Annotated[int, Field(ge=0, le=2**53 - 1)]
_Duration = Annotated[float, Field(ge=0, le=2**53 - 1, allow_inf_nan=False)]
_Ratio = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]
_Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


def p95(values: list[float]) -> float | None:
    """按最近秩取第 95 百分位。"""
    return sorted(values)[math.ceil(len(values) * 0.95) - 1] if values else None


class _Record(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)


class _Counts(_Record):
    cases: _Count
    required: _Count
    hits: _Count
    selected: _Count
    exact: _Count
    model_calls: _Count
    model_failures: _Count
    unknown_usage: _Count
    known_tokens: _Count


class _Summary(_Counts):
    mean_ms: _Duration
    precision: _Ratio | None
    recall: _Ratio | None


class Score(_Summary):
    f1: _Ratio | None


class CodexScore(Score):
    model: str
    effort: Literal["low"]


class Retrieval(_Record):
    id: str
    timestamp: str
    model: str
    head: str = Field(pattern=r"^[0-9a-f]{40}$")
    dirty: bool | None = None
    bank_sha256: _Digest
    static: Score
    gemma: Score
    codex: CodexScore | None = None


class Delivery(_Record):
    id: str
    timestamp: str
    cases: _Count
    filtered: _Count
    retained: _Count
    before_tokens: _Count
    after_tokens: _Count
    reread_tokens: _Count
    known_tokens: _Count
    usage_reports: _Count
    mean_ms: _Duration
    p95_ms: _Duration


class GemmaReports(_Record):
    retrieval: list[Retrieval] = Field(default_factory=list)
    delivery: list[Delivery] = Field(default_factory=list)
    skipped: int = 0
    limited: bool = False
    unavailable: bool = False


_Relation = Literal[
    "definition", "alternative", "test", "related_test", "caller", "reference", "interface"
]
_Match = Annotated[tuple[str, Annotated[int, Field(gt=0)], _Relation], Field(strict=False)]


class _RowCounts(_Counts):
    failed: _Count = Field(default=0, exclude=True)


class _StoredSummary(_Summary):
    failed: _Count = Field(default=0, exclude=True)


class _Query(_Record):
    id: str = Field(pattern=r"^[A-Z0-9]{2,8}$")
    status: Literal["found", "partial", "ambiguous", "not_found", "failed"]
    matches: list[_Match] = Field(max_length=10)
    missing: list[str] = Field(default_factory=list)
    elapsed_ms: _Duration
    counts: _RowCounts
    invalid: _Count = 0

    def check_alternatives(self, *, is_gemma: bool, definitions: int) -> None:
        alternatives = sum(relation == "alternative" for _, _, relation in self.matches)
        if not alternatives:
            return
        if (
            not is_gemma
            or self.status != "ambiguous"
            or "unique_definition" not in self.missing
            or definitions != 1
            or alternatives > 2
            or self.counts.model_calls != 1
            or self.counts.model_failures
            or self.counts.failed
        ):
            raise ValueError("备选定义与歧义记录不符")
        leaves = set()
        for name, _, relation in self.matches:
            if relation not in ("definition", "alternative"):
                continue
            path, _, qualified = name.partition(":")
            if not path or not all(part.isidentifier() for part in qualified.split(".")):
                raise ValueError("备选定义缺少有效限定名")
            leaves.add(qualified.rsplit(".", 1)[-1])
        if len(leaves) != 1:
            raise ValueError("备选定义与主定义不同名")

    def check_direct(self) -> None:
        relations = Counter(match[2] for match in self.matches)
        if (
            self.counts.model_calls != 1
            or self.counts.model_failures
            or self.counts.failed
            or not relations.keys() <= {"definition", "test", "caller"}
            or max(relations["test"], relations["caller"]) > 1
            or self.status in ("failed", "ambiguous")
            or (self.status == "not_found" and self.invalid)
            or (self.status == "found") != bool(relations["definition"] and not self.invalid)
        ):
            raise ValueError("直连明细与独立调用结果不符")


class _Group(_Record):
    rows: list[_Query] = Field(min_length=1, max_length=1024)
    summary: dict[str, object]

    def score(self, group: Literal["static", "gemma", "codex"]) -> Score:
        is_direct = group == "codex"
        totals: Counter[str] = Counter()
        elapsed_us = 0
        for row in self.rows:
            c = row.counts
            if ("invalid" in row.model_fields_set) != is_direct:
                raise ValueError("错选计数与检索组不符")
            if is_direct:
                row.check_direct()
            definitions = sum(m[2] == "definition" for m in row.matches)
            row.check_alternatives(is_gemma=group == "gemma", definitions=definitions)
            empty = row.status == "not_found" and not row.matches
            exact = (
                c.required == c.selected == c.hits and row.status != "failed"
                if c.required
                else empty
            )
            if (
                c.cases != 1
                or c.required > 3
                or c.selected > 3
                or c.hits > min(c.required, definitions)
                or c.exact != int(exact and not row.invalid)
                or c.selected != definitions + row.invalid
                or len({m[0] for m in row.matches}) != len(row.matches)
                or (row.status in ("failed", "not_found") and row.matches)
                or c.model_calls > 2
                or max(c.model_failures, c.unknown_usage) > c.model_calls
                or (c.model_calls == c.unknown_usage and c.known_tokens)
            ):
                raise ValueError("检索明细不一致")
            totals.update(c.model_dump())
            elapsed_us += round(row.elapsed_ms * 1000)
        # 沿用检索评测的微秒累计、每题均值与零分母语义。
        summary = _StoredSummary.model_validate(self.summary.get("all"))
        if is_direct and summary.failed:
            raise ValueError("直连汇总含失败题目")
        if summary.model_dump() != {
            **_summary(totals),
            "mean_ms": round(elapsed_us / len(self.rows) / 1000, 2),
        }:
            raise ValueError("检索汇总与逐题记录不一致")
        denominator = summary.required + summary.selected
        f1 = 2 * summary.hits / denominator if denominator else None
        return Score(**summary.model_dump(), f1=f1)


class _DirectGroup(_Group):
    model: str
    effort: Literal["low"]
    snapshot: _Digest


class _Comparison(_Record):
    bank_sha256: _Digest
    sources: dict[str, _Digest] = Field(min_length=1)
    codex: _DirectGroup

    def direct_score(self) -> CodexScore:
        direct = self.codex
        # 报告内的名称仅用于内存中的范围和摘要核对，不读当前工作区。
        if (
            not is_model_label("codex.requested", direct.model, "configured")
            or any(not is_public_source(p, include_frontend=False) for p in self.sources)
            or direct.snapshot != snapshot_digest(self.bank_sha256, self.sources)
        ):
            raise ValueError("直连型号或源码快照不匹配")
        return CodexScore(
            model=direct.model, effort=direct.effort, **direct.score("codex").model_dump()
        )


def _read_retrieval(data: object, name: str, timestamp: str) -> Retrieval | None:
    if not isinstance(data, dict) or "static" not in data:
        raise ValueError("缺少静态检索记录")
    if "gemma" not in data and "model" not in data and "codex" not in data:
        return None
    if not is_model_label("gemma.requested", data.get("model"), "requested"):
        raise ValueError("检索型号不可核实")
    static = _Group.model_validate(data["static"])
    gemma = _Group.model_validate(data.get("gemma"))
    comparison = _Comparison.model_validate(data) if "codex" in data else None
    groups = [gemma, comparison.codex] if comparison else [gemma]
    required = {row.id: row.counts.required for row in static.rows}
    if (
        len(required) != len(static.rows)
        or any(
            len(required) != len(group.rows)
            or required != {row.id: row.counts.required for row in group.rows}
            for group in groups
        )
        or any(row.counts.model_calls for row in static.rows)
    ):
        raise ValueError("检索对照组不匹配")
    return Retrieval.model_validate(
        {
            "id": name,
            "timestamp": timestamp,
            "model": data["model"],
            "head": data.get("head"),
            "dirty": data.get("dirty"),
            "bank_sha256": data.get("bank_sha256"),
            "static": static.score("static"),
            "gemma": gemma.score("gemma"),
            "codex": comparison.direct_score() if comparison else None,
        }
    )


_Size = Annotated[list[Annotated[int, Field(gt=0, le=65536)]], Field(min_length=2, max_length=2)]


class _Sample(_Record):
    tool: Literal["search_code", "inspect_code"]
    task: str = Field(min_length=1)
    files: list[str] = Field(min_length=2, max_length=8)
    target: str = Field(min_length=1)
    kept: list[str] = Field(min_length=1, max_length=8)
    choices: list[str] | None = Field(default=None, max_length=3)
    filtered: bool
    before: _Size
    after: _Size
    reread: _Size
    extra_ms: _Duration
    gemma_tokens: list[_Count] = Field(max_length=1)

    def check_sample(self) -> None:
        files, kept = set(self.files), set(self.kept)
        choices = set(self.choices or [])
        if (
            not all(files)
            or self.target not in files
            or len(files) != len(self.files)
            or len(kept) != len(self.kept)
            or not kept <= files
            or ("choices" in self.model_fields_set and self.choices is None)
            or not choices <= files
            or len(choices) != len(self.choices or [])
            or self.reread != self.before
            or any(tokens != (chars + 3) // 4 for chars, tokens in (self.before, self.after))
            or self.filtered != (kept != files)
            or (self.filtered and self.choices is not None and choices != kept)
            or (self.filtered and self.after[0] >= self.before[0])
            or (not self.filtered and self.after != self.before)
        ):
            raise ValueError("筛选明细不一致")


_SAMPLES = TypeAdapter(Annotated[list[_Sample], Field(min_length=1, max_length=1024)])


def _read_delivery(data: object, name: str, timestamp: str) -> Delivery:
    rows = _SAMPLES.validate_python(data, strict=True)
    for row in rows:
        row.check_sample()
    elapsed = [r.extra_ms for r in rows]
    tail = p95(elapsed)
    assert tail is not None
    return Delivery(
        id=name,
        timestamp=timestamp,
        cases=len(rows),
        filtered=sum(r.filtered for r in rows),
        retained=sum(r.target in r.kept for r in rows),
        before_tokens=sum(r.before[1] for r in rows),
        after_tokens=sum(r.after[1] for r in rows),
        reread_tokens=sum(r.reread[1] for r in rows if r.filtered),
        known_tokens=sum(sum(r.gemma_tokens) for r in rows),
        usage_reports=sum(bool(r.gemma_tokens) for r in rows),
        mean_ms=sum(elapsed) / len(rows),
        p95_ms=tail,
    )


def read_gemma_reports(directory: Path) -> GemmaReports:
    """仅枚举宿主目录的固定轮次。损坏的单轮不影响其他轮次。"""
    result = GemmaReports()
    files: list[tuple[int, Path]] = []
    try:
        if directory.resolve() != directory.absolute():
            raise OSError("报告目录经过重定向")
        with os.scandir(directory) as entries:
            for index, entry in enumerate(entries):
                if index >= _MAX_ENTRIES:
                    result.limited = True
                    break
                match = _ROUND.fullmatch(entry.name)
                if not match:
                    continue
                try:
                    folder = directory / entry.name
                    if folder.is_symlink() or folder.is_junction() or not folder.is_dir():
                        raise OSError("轮次目录不可用")
                    path = folder / ("report.json" if match[1] == "retrieval" else "metrics.json")
                    files.append((path.lstat().st_mtime_ns, path))
                except OSError:
                    result.skipped += 1
    except (OSError, RuntimeError):
        return GemmaReports(unavailable=True)
    if len(files) > _MAX_REPORTS:
        result.limited = True
    for modified, path in sorted(files, reverse=True)[:_MAX_REPORTS]:
        try:
            timestamp = datetime.fromtimestamp(modified / 10**9, UTC).isoformat()
            data = parse_unique_json(read_snapshot(path, _REPORT_BYTES).decode("utf-8-sig"))
            if path.lstat().st_mtime_ns != modified:
                raise OSError("报告已更新")
            name = path.parent.name
            if path.name == "metrics.json":
                result.delivery.append(_read_delivery(data, name, timestamp))
            elif report := _read_retrieval(data, name, timestamp):
                result.retrieval.append(report)
        except (OSError, RuntimeError, ValueError, OverflowError):
            result.skipped += 1
    return result
