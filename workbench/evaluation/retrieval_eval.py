"""在同一批项目源码上对照静态检索、Gemma 辅助和可选的 Codex 直连。"""

import argparse
import json
import subprocess
from collections import Counter
from hashlib import sha256
from pathlib import Path
from time import perf_counter
from typing import Annotated
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from backend.config import get_assist_llm
from workbench.evaluation.code_cases import Search
from workbench.evaluation.code_eval import _summary
from workbench.logger.event_labels import is_model_label
from workbench.models.codex_workspace import configured_codex_model
from workbench.monitor.backend.json_body import parse_unique_json
from workbench.retrieval import CodeRetriever, RetrievalRequest, RetrievalResult
from workbench.retrieval.code_index import Symbol
from workbench.retrieval.index import SourceIndex, _is_test
from workbench.retrieval.query import can_discover
from workbench.tools.file_snapshot import read_snapshot
from workbench.tools.retrieval_scope import load_sources

_ROOT = Path(__file__).resolve().parents[2]
_BANK = Path(__file__).with_name("retrieval-cases.json")
_RANKING_HISTORY = Path(__file__).with_name("retrieval-ranking-history.json")


class Case(Search):
    caller: str | None = None
    test: str | None = None


def validate_cases(raw: bytes, symbols: dict[str, Symbol]) -> list[Case]:
    """只在判分端读取答案，按同一快照检查符号和一跳关系是否仍有效。"""
    cases = TypeAdapter(list[Case]).validate_python(parse_unique_json(raw.decode("utf-8")))
    if not cases or len({c.id for c in cases}) != len(cases):
        raise ValueError("题库为空或题号重复")
    for c in cases:
        expected = set(c.expected)
        if (
            len(expected) != len(c.expected)
            or not expected <= symbols.keys()
            or any(k.startswith("tests/") for k in expected)
            or (c.id.startswith("N") != (not expected))
            or (c.id.startswith("A") and len(expected) < 2)
            or (c.id.startswith("R") != bool(c.caller or c.test))
        ):
            raise ValueError(f"{c.id} 主定义或题型无效")
        if c.id.startswith("A"):
            leaf = c.expected[0].partition(":")[2].rsplit(".", 1)[-1]
            actual = {
                name
                for name in symbols
                if not _is_test(name.partition(":")[0])
                and name.partition(":")[2].rsplit(".", 1)[-1] == leaf
            }
            if actual != expected:
                raise ValueError(f"{c.id} 同名定义与源码快照不符")
        if c.id.startswith("R") and (
            not c.caller
            or not c.test
            or c.caller not in symbols
            or c.test not in symbols
            or c.caller.startswith("tests/")
            or not c.test.startswith("tests/")
            or not expected <= symbols[c.caller].calls
            or not expected <= symbols[c.test].refs
        ):
            raise ValueError(f"{c.id} 调用方或测试证据已失效")
    return cases


def score_case(case: Case, result: RetrievalResult, symbols: dict[str, Symbol]) -> Counter[str]:
    names = {m.name for m in result.matches}
    if len(names) != len(result.matches) or any(
        m.name not in symbols or m.line != symbols[m.name].start for m in result.matches
    ):
        raise ValueError(f"{case.id} 检索位置重复或与源快照不符")
    required = set(case.expected)
    selected = {m.name for m in result.matches if m.relation == "definition"}
    has_caller = any(m.name == case.caller and m.relation == "caller" for m in result.matches)
    has_test = any(m.name == case.test and m.relation == "test" for m in result.matches)
    is_empty = not names and result.status == "not_found"
    is_ambiguous = result.status == "ambiguous" and result.needs_codex
    is_exact = selected == required and result.status != "failed" if required else is_empty
    return Counter(
        cases=1,
        required=len(required),
        hits=len(required & selected),
        selected=len(selected),
        exact=int(is_exact),
        empty=int(not required),
        correct_empty=int(not required and is_empty),
        ambiguous=int(case.id.startswith("A") and is_ambiguous),
        related=int(bool(case.caller)),
        caller_hits=int(has_caller),
        test_hits=int(has_test),
        needs_codex=int(result.needs_codex),
        failed=int(result.status == "failed"),
        model_calls=result.model_calls,
        model_failures=result.model_failures,
        unknown_usage=result.model_calls - result.model_usage_reports,
        known_tokens=result.model_tokens or 0,
    )


def ranking_bank() -> tuple[str, dict[str, list[str]]]:
    """旧轮次只根据相同字节的题库认定主定义是否命中。"""
    raw = read_snapshot(_BANK, 128 * 1024)
    cases = TypeAdapter(list[Case]).validate_json(raw)
    expected = {case.id: case.expected for case in cases}
    if len(expected) != len(cases) or any(len(set(v)) != len(v) for v in expected.values()):
        raise ValueError("排序题库包含重复项")
    return sha256(raw).hexdigest(), expected


class _RankingHistory(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    bank_sha256: list[Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]]
    expected: dict[str, list[str]]


def historical_ranking_banks() -> dict[str, dict[str, list[str]]]:
    """只为已冻结题库的原始指纹恢复主定义答案。"""
    raw = read_snapshot(_RANKING_HISTORY, 128 * 1024).decode("utf-8")
    record = _RankingHistory.model_validate(parse_unique_json(raw))
    if not record.expected or any(len(set(v)) != len(v) for v in record.expected.values()):
        raise ValueError("历史排序答案为空或包含重复项")
    return dict.fromkeys(record.bank_sha256, record.expected)


def matching_ranks(names: tuple[str, ...], expected: list[str]) -> list[int]:
    return [i for i, name in enumerate(names, 1) if name in expected]


def evaluate(
    cases: list[Case],
    sources: dict[str, str],
    symbols: dict[str, Symbol],
    *,
    use_gemma: bool,
    direct_model: str | None = None,
    progress: Path | None = None,
) -> dict[str, object]:
    if direct_model and use_gemma:
        raise ValueError("直连与本机辅助必须独立")
    start = perf_counter()
    retriever = None if direct_model else CodeRetriever(sources)
    index_ms = round((perf_counter() - start) * 1000, 2)
    rows = []
    groups: dict[str, Counter[str]] = {}
    elapsed: Counter[str] = Counter()
    for case in cases:
        invalid = 0
        initial: list[tuple[str, ...]] = []
        if retriever is None:
            from workbench.evaluation.direct_retrieval import retrieve_direct

            assert direct_model
            print(f"Codex {case.id} started", flush=True)
            result, invalid = retrieve_direct(case.question, sources, symbols, direct_model)
        else:
            result = retriever.retrieve(
                RetrievalRequest(
                    task=case.question,
                    role="backend_developer",
                    scope=tuple(sources),
                    use_gemma=use_gemma,
                    max_results=10,
                ),
                on_initial=initial.append if not use_gemma else None,
            )
        counts = score_case(case, result, symbols)
        # 答案不传给检索器。保留名次用于题库更新后的历史复核，直连无效项已丢失原顺序。
        ranks = {}
        if not invalid:
            final = tuple(m.name for m in result.matches if m.relation == "definition")
            ranks["hit_ranks"] = matching_ranks(final, case.expected)
        if initial:
            ranks["initial_ranks"] = matching_ranks(initial[0], case.expected)
        if invalid:
            counts["selected"] += invalid
            counts["exact"] = 0
        eligible = can_discover(case.question)
        for group in ("all", case.id[0], "eligible" if eligible else "bypassed"):
            groups.setdefault(group, Counter()).update(counts)
            elapsed[group] += round(result.elapsed_ms * 1000)
        rows.append(
            {
                "id": case.id,
                "eligible": eligible,
                "status": result.status,
                "missing": result.missing,
                "elapsed_ms": result.elapsed_ms,
                "counts": counts,
                **ranks,
                "matches": [(m.name, m.line, m.relation) for m in result.matches],
                **({"invalid": invalid} if direct_model else {}),
            }
        )
        if progress:
            with progress.open("a", encoding="utf8") as stream:
                stream.write(json.dumps(rows[-1], ensure_ascii=False) + "\n")
            print(f"Codex {case.id} completed {result.elapsed_ms} ms", flush=True)
    summary = {
        group: {**_summary(counts), "mean_ms": round(elapsed[group] / counts["cases"] / 1000, 2)}
        for group, counts in groups.items()
    }
    print(direct_model or ("gemma" if use_gemma else "static"), summary["all"], flush=True)
    if direct_model:
        return {"model": direct_model, "effort": "low", "summary": summary, "rows": rows}
    return {"index_ms": index_ms, "summary": summary, "rows": rows}


def snapshot_digest(bank_sha256: str, sources: dict[str, str]) -> str:
    """将独立直连结果绑定到同一题库与所有允许文件的内容。"""
    manifest = json.dumps([bank_sha256, sources], sort_keys=True, separators=(",", ":"))
    return sha256(manifest.encode()).hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gemma", action="store_true", help="静态组后再运行本机模型辅助组")
    parser.add_argument(
        "--codex", action="store_true", help="和 --gemma 同用，按题真实调用只读 Codex"
    )
    args = parser.parse_args()
    if args.codex and not args.gemma:
        parser.error("三方对照必须同时指定 --gemma 和 --codex")
    direct_model = configured_codex_model() if args.codex else None
    if args.codex and not is_model_label("codex.requested", direct_model, "configured"):
        parser.error("当前 Codex 型号无法在监测台核验")
    raw = read_snapshot(_BANK, 128 * 1024)
    sources = load_sources(_ROOT, include_frontend=False)
    index = SourceIndex(sources)
    if index.errors:
        raise ValueError("题库源码快照存在未解析文件")
    symbols = index.symbols
    cases = validate_cases(raw, symbols)
    bank_sha256 = sha256(raw).hexdigest()
    fingerprints = {p: sha256(s.encode()).hexdigest() for p, s in sources.items()}
    report: dict[str, object] = {
        "head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=_ROOT).decode().strip(),
        "dirty": bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=_ROOT)),
        "bank_sha256": bank_sha256,
        "sources": fingerprints,
        "symbols": len(symbols),
        "static": evaluate(cases, sources, symbols, use_gemma=False),
    }
    if args.gemma:
        report["model"] = get_assist_llm("retrieval").require_ollama()
        report["gemma"] = evaluate(cases, sources, symbols, use_gemma=True)
    suffix = uuid4().hex
    target = _ROOT / "output/tests" / f"retrieval-{suffix}"
    if target.resolve() != target:
        raise OSError("评测报告目录经过重定向")
    staging = target.with_name(f"pending-retrieval-{suffix}")
    staging.mkdir(parents=True)
    if direct_model:
        print(staging, flush=True)
        (staging / "baseline.json").write_text(json.dumps(report), encoding="utf8")
        direct = evaluate(
            cases,
            sources,
            symbols,
            use_gemma=False,
            direct_model=direct_model,
            progress=staging / "completed.jsonl",
        )
        direct["snapshot"] = snapshot_digest(bank_sha256, fingerprints)
        report["codex"] = direct
    (staging / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    staging.rename(target)
    print(target / "report.json")


if __name__ == "__main__":
    main()
