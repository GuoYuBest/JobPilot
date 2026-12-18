"""在同一批项目源码上对照静态与本机 Gemma 辅助检索。"""

import argparse
import json
import subprocess
from collections import Counter
from hashlib import sha256
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from pydantic import TypeAdapter

from backend.config import get_assist_llm
from workbench.evaluation.code_cases import Search
from workbench.evaluation.code_eval import _summary
from workbench.retrieval import CodeRetriever, RetrievalRequest, RetrievalResult
from workbench.retrieval.code_index import Symbol
from workbench.retrieval.index import SourceIndex
from workbench.retrieval.query import can_discover
from workbench.tools.file_snapshot import read_snapshot
from workbench.tools.retrieval_scope import load_sources

_ROOT = Path(__file__).resolve().parents[2]
_BANK = Path(__file__).with_name("retrieval-cases.json")


class Case(Search):
    caller: str | None = None
    test: str | None = None


def validate_cases(raw: bytes, symbols: dict[str, Symbol]) -> list[Case]:
    """只在判分端读取答案，按同一快照检查符号和一跳关系是否仍有效。"""
    cases = TypeAdapter(list[Case]).validate_json(raw)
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


def evaluate(
    cases: list[Case], sources: dict[str, str], symbols: dict[str, Symbol], *, use_gemma: bool
) -> dict[str, object]:
    start = perf_counter()
    retriever = CodeRetriever(sources)
    index_ms = round((perf_counter() - start) * 1000, 2)
    rows = []
    groups: dict[str, Counter[str]] = {}
    elapsed: Counter[str] = Counter()
    for case in cases:
        result = retriever.retrieve(
            RetrievalRequest(
                task=case.question,
                role="backend_developer",
                scope=tuple(sources),
                use_gemma=use_gemma,
                max_results=10,
            )
        )
        counts = score_case(case, result, symbols)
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
                "matches": [(m.name, m.line, m.relation) for m in result.matches],
            }
        )
    summary = {
        group: {**_summary(counts), "mean_ms": round(elapsed[group] / counts["cases"] / 1000, 2)}
        for group, counts in groups.items()
    }
    print("gemma" if use_gemma else "static", summary["all"], flush=True)
    return {"index_ms": index_ms, "summary": summary, "rows": rows}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gemma", action="store_true", help="静态组后再运行本机模型辅助组")
    args = parser.parse_args()
    raw = read_snapshot(_BANK, 128 * 1024)
    sources = load_sources(_ROOT, include_frontend=False)
    index = SourceIndex(sources)
    if index.errors:
        raise ValueError("题库源码快照存在未解析文件")
    symbols = index.symbols
    cases = validate_cases(raw, symbols)
    report = {
        "head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=_ROOT).decode().strip(),
        "dirty": bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=_ROOT)),
        "bank_sha256": sha256(raw).hexdigest(),
        "sources": {p: sha256(s.encode()).hexdigest() for p, s in sources.items()},
        "symbols": len(symbols),
        "static": evaluate(cases, sources, symbols, use_gemma=False),
    }
    if args.gemma:
        report["model"] = get_assist_llm("retrieval").require_ollama()
        report["gemma"] = evaluate(cases, sources, symbols, use_gemma=True)
    target = _ROOT / "output/tests" / f"retrieval-{uuid4().hex}"
    if target.resolve() != target:
        raise OSError("评测报告目录经过重定向")
    target.mkdir(parents=True)
    (target / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(target / "report.json")


if __name__ == "__main__":
    main()
