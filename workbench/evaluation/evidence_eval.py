"""在同一公开 Python 快照上检查 Gemma 选材与角色摘录。默认只检查标注。"""

import argparse
import subprocess
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from backend.config import get_assist_llm
from workbench.agents import Role
from workbench.context.code_map import (
    _build_evidence_cards,
    select_handoff_evidence,
    select_role_evidence,
)
from workbench.context.role_evidence import _candidates, collect_evidence
from workbench.context.source_context import render_role_evidence
from workbench.models.query_features import select_candidates
from workbench.monitor.backend.json_body import parse_unique_json
from workbench.retrieval.code_index import Symbol
from workbench.retrieval.code_search import (
    _IDENTIFIER,
    _SOURCE,
    build_candidate_cards,
    matches_symbol,
    symbol_scores,
)
from workbench.retrieval.index import SourceIndex, _is_test
from workbench.retrieval.query import SOURCE_PATH
from workbench.retrieval.search import rank_file_candidates
from workbench.retrieval.semantic_rank import open_ranker
from workbench.tools.file_snapshot import read_snapshot
from workbench.tools.retrieval_scope import load_sources

from .evidence_report import (
    Audience,
    EvidenceRanking,
    EvidenceReport,
    EvidenceRow,
    Outcome,
    Split,
    Stage,
    case_ids,
)
from .retrieval_eval import matching_ranks, snapshot_digest

_ROOT = Path(__file__).resolve().parents[2]
_BANK = Path(__file__).with_name("evidence-cases.json")
_ROLES: dict[Audience, tuple[Role, str]] = {
    "planning": (Role.PROJECT_MANAGER, "document"),
    "development": (Role.BACKEND_DEVELOPER, "task"),
    "testing": (Role.TEST_ENGINEER, "test"),
    "review": (Role.CODE_REVIEWER, "review"),
}


class EvidenceCase(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    id: str = Field(pattern=r"^[A-F]\d{2}$")
    task: str = Field(min_length=1, max_length=4096)
    role: Audience
    primary: str
    related: str | None = None
    anchor: str | None = Field(default=None, min_length=1)
    handoff: list[str] = Field(default_factory=list, max_length=8)

    @property
    def target(self) -> str:
        return self.related or self.primary

    def marked_line(self, symbol: Symbol) -> str:
        """仅接受目标定义里唯一的源码行，标题、摘要、其他文件同号行均不算。"""
        if not self.anchor or not self.anchor.strip():
            raise ValueError(f"{self.id} 缺少关键行")
        rows = [
            f"{number}: {line}"
            for number, line in enumerate(symbol.code.split("\n"), symbol.start)
            if self.anchor in line
        ]
        if len(rows) != 1:
            raise ValueError(f"{self.id} 关键行已失效或不唯一")
        return rows[0]


def _definitions(index: SourceIndex, path: str) -> list[Symbol]:
    return [s for name, s in index.local_python.items() if name.partition(":")[0] == path]


def _check_case(case: EvidenceCase, index: SourceIndex) -> None:
    group = case.id[0]
    paths = SOURCE_PATH.findall(case.task)
    if (
        case.primary not in index.local_python
        or case.target not in index.symbols
        or paths != [case.primary.partition(":")[0]]
        or not _SOURCE.fullmatch(paths[0])
        or _is_test(paths[0])
        or (group in "BC") != (case.related is not None)
        or case.related == case.primary
    ):
        raise ValueError(f"{case.id} 目标、路径或题型无效")
    if group == "E":
        if (
            case.anchor is not None
            or case.primary not in case.handoff
            or len(case.handoff) < 3
            or not set(case.handoff) <= index.local_python.keys()
        ):
            raise ValueError(f"{case.id} 交接候选无效")
        _build_evidence_cards(case.task, [index.symbols[key] for key in case.handoff])
        return
    definitions = _definitions(index, paths[0])
    _build_evidence_cards(case.task, definitions)
    names = set(_IDENTIFIER.findall(case.task))
    named = {s.name for s in definitions if matches_symbol(s.name, names)}
    if (
        case.handoff
        or not 2 <= len(definitions) <= 64
        or (named and named != {case.primary})
        or not any(weight > 0 for weight in symbol_scores(case.task, definitions).values())
    ):
        raise ValueError(f"{case.id} 无法按文件内混合检索规则定位")
    # 主定义来自本文件，关联证据还包括应用工厂内的路由。
    case.marked_line(index.symbols[case.target])


def validate_bank(raw: bytes, index: SourceIndex, split: Split) -> list[EvidenceCase]:
    cases = TypeAdapter(list[EvidenceCase]).validate_python(parse_unique_json(raw.decode("utf8")))
    by_id = {case.id: case for case in cases}
    diagnostic = case_ids("diagnostic")
    blind = case_ids("holdout")
    if (
        index.errors
        or index.duplicates
        or len(by_id) != len(cases)
        or set(by_id) != set(diagnostic + blind)
        or len({c.task for c in cases}) != len(cases)
        or len({c.primary for c in cases}) != len(cases)
    ):
        raise ValueError("源码无法解析、题号不全或题目重复")
    for case in cases:
        _check_case(case, index)

    def files(ids: list[str]) -> set[str]:
        return {
            s.partition(":")[0]
            for i in ids
            for s in (by_id[i].primary, by_id[i].target, *by_id[i].handoff)
        }

    if files(diagnostic) & files(blind):
        raise ValueError("诊断题和盲题标注文件重叠")
    return [by_id[i] for i in case_ids(split)]


def _delivered(
    case: EvidenceCase, chosen: list[str], index: SourceIndex, sources: dict[str, str]
) -> bool:
    role, phase = _ROLES[case.role]
    evidence = collect_evidence(chosen, index, sources)
    text = render_role_evidence(evidence, phase, role, hints={}, rows={})
    position = chosen.index(case.target)
    symbol = evidence.excerpts[position]
    header = f"代码{position + 1} {symbol.name} L{symbol.start}-{symbol.end}\n"
    section = text.partition(header)[2].partition("\n代码")[0]
    return case.marked_line(symbol) in section.split("\n")


def evaluate_case(case: EvidenceCase, index: SourceIndex, sources: dict[str, str]) -> EvidenceRow:
    """只把题面和合法候选交给现有模型。按首次缺口归类，后续环节不记为漏选。"""
    start = perf_counter()
    usage: list[int] = []
    calls = 0
    selected: list[Symbol] = []

    def get_primary_rank(symbols: list[Symbol]) -> int:
        ranks = matching_ranks(tuple(s.name for s in symbols), [case.primary])
        return ranks[0] if ranks else 0

    def finish(stage: Stage, outcome: Outcome) -> EvidenceRow:
        ranking = None
        if stage != "handoff":
            ranking = EvidenceRanking(
                pool_size=len(pool),
                initial_rank=initial_rank,
                selected=len(selected),
                hit_rank=get_primary_rank(selected),
            )
        return EvidenceRow(
            id=case.id,
            role=case.role,
            stage=stage,
            outcome=outcome,
            calls=calls,
            known_tokens=sum(usage),
            usage_reports=len(usage),
            elapsed_ms=round((perf_counter() - start) * 1000, 2),
            **({"ranking": ranking} if ranking else {}),
        )

    if case.handoff:
        cards = [index.symbols[name] for name in case.handoff]
        calls = 1
        try:
            result = select_handoff_evidence(case.task, cards, record_tokens=usage.append)
        except RuntimeError:
            return finish("handoff", "model_error")
        return finish("handoff", "passed" if result == (case.primary,) else "wrong_handoff")

    path = SOURCE_PATH.findall(case.task)[0]
    pool = rank_file_candidates(case.task, _definitions(index, path))
    initial_rank = get_primary_rank(pool)
    if not pool:
        return finish("rank", "pool_empty")
    if not initial_rank:
        return finish("rank", "not_recalled")
    calls = 1
    try:
        ids = select_candidates(
            case.task, build_candidate_cards(pool), for_definitions=True, record_tokens=usage.append
        )
    except RuntimeError:
        return finish("primary", "model_error")
    selected = [index.symbols[pool[i - 1].name] for i in ids]
    if [s.name for s in selected] != [case.primary]:
        return finish("primary", "wrong_primary")

    candidates = _candidates(index, selected, case.task)
    if case.related and case.related not in {s.name for _, s in candidates}:
        return finish("role", "related_absent")
    role, _ = _ROLES[case.role]
    if len(candidates) > 1:
        calls += 1
    try:
        choices = select_role_evidence(case.task, candidates, record_tokens=usage.append)
    except RuntimeError:
        return finish("role", "model_error")
    chosen = [selected[0].name, *(candidates[i - 1][1].name for i in choices[role])]
    if case.related and case.related not in chosen:
        return finish("role", "wrong_related")
    visible = _delivered(case, chosen, index, sources)
    return finish("excerpt", "passed" if visible else "excerpt_missing")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--execute", action="store_true", help="实际运行本机 BGE 和 Gemma")
    parser.add_argument("--holdout", action="store_true", help="仅使用保留的盲测集")
    args = parser.parse_args()
    split: Split = "holdout" if args.holdout else "diagnostic"
    raw = read_snapshot(_BANK, 128 * 1024)
    sources = load_sources(_ROOT, include_frontend=False)
    index = SourceIndex(sources)
    cases = validate_bank(raw, index, split)
    bank = sha256(raw).hexdigest()
    fingerprints = {name: sha256(text.encode()).hexdigest() for name, text in sources.items()}
    snapshot = snapshot_digest(bank, fingerprints)
    print(f"{split} {len(cases)} / 60 · {snapshot}", flush=True)
    if not args.execute:
        return
    model = get_assist_llm("retrieval").require_gemma()
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=_ROOT).decode().strip()
    dirty = bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=_ROOT))
    output = _ROOT / "output/tests"
    if output.resolve() != output:
        raise OSError("报告目录经过重定向")
    suffix = uuid4().hex
    target = output / f"evidence-{suffix}"
    pending = output / f"pending-evidence-{suffix}"
    pending.mkdir(parents=True)
    print(pending, flush=True)
    rows = []
    with open_ranker(), (pending / "progress.jsonl").open("x", encoding="utf8") as stream:
        for case in cases:
            row = evaluate_case(case, index, sources)
            rows.append(row)
            print(row.model_dump_json(), file=stream, flush=True)
            print(case.id, row.outcome, row.calls, row.known_tokens, flush=True)
    report = EvidenceReport(
        id=target.name,
        timestamp=datetime.now(UTC).isoformat(),
        model=model,
        head=head,
        dirty=dirty,
        bank_sha256=bank,
        snapshot=snapshot,
        split=split,
        rows=rows,
    )
    (pending / "report.json").write_text(report.model_dump_json(indent=2), encoding="utf8")
    pending.rename(target)
    print(target)


if __name__ == "__main__":
    main()
