"""只读核对本机 Gemma 对照记录。页面只获得聚合指标和受限标识。"""

import math
import os
import re
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from statistics import fmean
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from workbench.evaluation.code_eval import _summary
from workbench.evaluation.evidence_report import EvidenceReport
from workbench.evaluation.retrieval_eval import (
    historical_ranking_banks,
    matching_ranks,
    ranking_bank,
    snapshot_digest,
)
from workbench.logger.event_labels import is_model_label
from workbench.tools.file_snapshot import read_snapshot
from workbench.tools.retrieval_scope import is_public_source

from .assist_report import AssistReport
from .compare_report import CompareReport, read_comparison
from .json_body import parse_unique_json

_ROUND = re.compile(r"(retrieval|search-delivery|evidence|assist|compare)-[0-9a-f]{32}")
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
    recall_at_5: _Ratio | None = Field(default=None, exclude_if=lambda v: v is None)
    rerank_recall_at_5: _Ratio | None = Field(default=None, exclude_if=lambda v: v is None)
    mrr: _Ratio | None = Field(default=None, exclude_if=lambda v: v is None)
    ranking_cases: _Count | None = Field(default=None, exclude_if=lambda v: v is None)
    initial_replayed: bool = Field(default=False, exclude_if=lambda v: not v)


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
    evidence: list[EvidenceReport] = Field(default_factory=list)
    assist: list[AssistReport] = Field(default_factory=list)
    compare: list[CompareReport] = Field(default_factory=list)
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


type _Ranks = list[Annotated[int, Field(ge=1, le=5)]]


class _Query(_Record):
    id: str = Field(pattern=r"^[A-Z0-9]{2,8}$")
    status: Literal["found", "partial", "ambiguous", "not_found", "failed"]
    matches: list[_Match] = Field(max_length=10)
    missing: list[str] = Field(default_factory=list)
    elapsed_ms: _Duration
    counts: _RowCounts
    invalid: _Count = 0
    hit_ranks: _Ranks | None = Field(default=None, max_length=3)
    initial_ranks: _Ranks | None = Field(default=None, max_length=3)

    def definitions(self) -> tuple[str, ...]:
        return tuple(name for name, _, rel in self.matches if rel == "definition")

    def check_ranks(self, is_static: bool) -> None:
        hits = self.hit_ranks
        if hits is not None and (
            self.invalid
            or hits != sorted(set(hits))
            or len(hits) != self.counts.hits
            or any(i > self.counts.selected for i in hits)
        ):
            raise ValueError("最终主定义命中名次不符")
        initial = self.initial_ranks
        if initial is not None and (
            not is_static
            or initial != sorted(set(initial))
            or len(initial) > self.counts.required
            or [i for i in initial if i <= 3] != hits
            or (initial != hits and (self.counts.selected != 3 or "truncated" not in self.missing))
        ):
            raise ValueError("初排名次与静态结果不符")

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
            row.check_ranks(group == "static")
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


class _Replay(_Record):
    snapshot: _Digest
    initial: dict[str, Annotated[list[str], Field(max_length=5)]] = Field(max_length=1024)


def _replay_initial(
    directory: Path, data: dict[str, object], rows: list[_Query], answers: dict[str, list[str]]
) -> list[list[int]] | None:
    """仅复用绑定题库与源码的离线静态重放。路径不接受报告中提供的文件名。"""
    try:
        sources = TypeAdapter(dict[str, _Digest]).validate_python(data.get("sources"), strict=True)
        if not sources or not all(is_public_source(p, include_frontend=False) for p in sources):
            return None
        key = snapshot_digest(str(data["bank_sha256"]), sources)
        raw = read_snapshot(directory / f"initial-{key}.json", 128 * 1024)
        replay = _Replay.model_validate(parse_unique_json(raw.decode("utf8")))
        if replay.snapshot != key or replay.initial.keys() != answers.keys():
            return None
        ranks = []
        for row in rows:
            names = replay.initial[row.id]
            if (
                len(set(names)) != len(names)
                or tuple(names[:3]) != row.definitions()
                or (len(names) > 3) != ("truncated" in row.missing)
                or any(name.partition(":")[0] not in sources for name in names)
            ):
                return None
            ranks.append(matching_ranks(tuple(names), answers[row.id]))
        return ranks
    except (OSError, RuntimeError, ValueError, OverflowError):
        # 旁注缺失或失效只影响初排，不丢弃历史成绩。
        return None


def _score_order(score: Score, rows: list[_Query], answers: dict[str, list[str]] | None) -> None:
    positives = [row for row in rows if row.counts.required]
    if not positives:
        return
    score.ranking_cases = len(positives)
    reciprocals = []
    for row in positives:
        hits = row.hit_ranks
        if answers is not None and not row.invalid:
            actual = matching_ranks(row.definitions(), answers[row.id])
            if len(actual) != row.counts.hits or (hits is not None and actual != hits):
                raise ValueError("主定义命中与题库不符")
            hits = actual
        if hits is not None:
            reciprocals.append(1 / hits[0] if hits else 0.0)
    if len(reciprocals) == len(positives):
        score.mrr = fmean(reciprocals)


def _rankings(
    report: Retrieval,
    static: _Group,
    gemma: _Group,
    comparison: _Comparison | None,
    directory: Path,
    data: dict[str, object],
    bank: tuple[str, dict[str, list[str]]] | None,
) -> None:
    answers = bank[1] if bank and report.bank_sha256 == bank[0] else None
    if answers is not None and {k: len(v) for k, v in answers.items()} != {
        row.id: row.counts.required for row in static.rows
    }:
        raise ValueError("题库与逐题分母不匹配")
    _score_order(report.static, static.rows, answers)
    _score_order(report.gemma, gemma.rows, answers)
    if comparison and report.codex:
        _score_order(report.codex, comparison.codex.rows, answers)
    if not report.static.ranking_cases:
        return
    # 当前辅助组最终最多三个主定义，旁证和同名备选不占排名。
    report.gemma.rerank_recall_at_5 = fmean(
        r.counts.hits / r.counts.required for r in gemma.rows if r.counts.required
    )
    initial = [row.initial_ranks for row in static.rows]
    if answers and all(ranks is None for ranks in initial):
        replay = _replay_initial(directory, data, static.rows, answers)
        if replay is not None:
            initial = list(replay)
            report.static.initial_replayed = report.gemma.initial_replayed = True
    recalls = [
        len(hits) / row.counts.required
        for row, hits in zip(static.rows, initial, strict=True)
        if row.counts.required and hits is not None
    ]
    if len(recalls) == report.static.ranking_cases:
        report.static.recall_at_5 = report.gemma.recall_at_5 = fmean(recalls)


def _read_retrieval(
    data: object,
    name: str,
    timestamp: str,
    directory: Path,
    bank: tuple[str, dict[str, list[str]]] | None,
) -> Retrieval | None:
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
    report = Retrieval.model_validate(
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
    _rankings(report, static, gemma, comparison, directory, data, bank)
    return report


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
                    path = folder / (
                        "metrics.json" if match[1] == "search-delivery" else "report.json"
                    )
                    files.append((path.lstat().st_mtime_ns, path))
                except OSError:
                    result.skipped += 1
    except (OSError, RuntimeError):
        return GemmaReports(unavailable=True)
    if len(files) > _MAX_REPORTS:
        result.limited = True
    banks: dict[str, dict[str, list[str]]] = {}
    if any(p.parent.name.startswith("retrieval-") for _, p in files):
        try:
            banks.update(historical_ranking_banks())
        except (ValueError, RuntimeError, OSError):
            pass
        try:
            current_id, current_expected = ranking_bank()
            banks[current_id] = current_expected
        except (ValueError, RuntimeError, OSError):
            pass
    for modified, path in sorted(files, reverse=True)[:_MAX_REPORTS]:
        try:
            timestamp = datetime.fromtimestamp(modified / 10**9, UTC).isoformat()
            data = parse_unique_json(read_snapshot(path, _REPORT_BYTES).decode("utf-8-sig"))
            if path.lstat().st_mtime_ns != modified:
                raise OSError("报告已更新")
            name = path.parent.name
            if name.startswith("compare-"):
                result.compare.append(read_comparison(path.parent, data, _REPORT_BYTES))
            elif name.startswith("assist-"):
                assist = AssistReport.model_validate(data)
                if assist.id != name:
                    raise ValueError("辅助题库报告与轮次目录不一致")
                result.assist.append(assist)
            elif name.startswith("evidence-"):
                evidence = EvidenceReport.model_validate(data)
                if evidence.id != name:
                    raise ValueError("专项报告与轮次目录不一致")
                result.evidence.append(evidence)
            elif path.name == "metrics.json":
                result.delivery.append(_read_delivery(data, name, timestamp))
            else:
                bank_id = data.get("bank_sha256") if isinstance(data, dict) else None
                expected = banks.get(bank_id) if isinstance(bank_id, str) else None
                bank = (
                    (bank_id, expected)
                    if isinstance(bank_id, str) and expected is not None
                    else None
                )
                if report := _read_retrieval(data, name, timestamp, directory, bank):
                    result.retrieval.append(report)
        except (OSError, RuntimeError, ValueError, OverflowError):
            result.skipped += 1
    result.evidence.sort(key=lambda r: datetime.fromisoformat(r.timestamp), reverse=True)
    result.assist.sort(key=lambda r: datetime.fromisoformat(r.timestamp), reverse=True)
    result.compare.sort(key=lambda r: datetime.fromisoformat(r.timestamp), reverse=True)
    return result
