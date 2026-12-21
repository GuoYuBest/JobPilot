"""显式执行合成材料保真评测，仅调用本机 Gemma。"""

import argparse
import json
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from backend.config import DevelopmentLogSettings, get_assist_llm
from workbench.agents.handoff_summary import compact_handoff
from workbench.evaluation.history_eval import evaluate_history
from workbench.logger import (
    configure_llm_logging,
    is_request_tracked,
    log_event,
    request_context,
    shutdown_llm_logging,
)
from workbench.models.material_selection import use_gemma_material
from workbench.tools.agent_tools import _result
from workbench.tools.material_delivery import KINDS, compact_reply
from workbench.tools.tool_reply import decode_reply


@dataclass(frozen=True)
class Case:
    name: str
    tool: str
    arguments: dict[str, object]
    text: str
    facts: tuple[str, ...] = ()
    failed: bool = False
    markers: tuple[str, ...] = ()


def material_cases() -> Iterator[Case]:
    """正例需缩短且保留金标，保护例须逐字相同并且不发生模型调用。"""
    lines = [f"{i}:     log_progress('processing item {i:03d}')" for i in range(1, 91)]
    lines[0] = "1: def validate(amount):"
    lines[2] = "3:     amount = normalize_amount(amount)"
    lines[28:30] = ["29:     if amount < 0:", "30:         raise ValueError('negative')"]
    lines[-1] = "90:     return amount"
    items: dict[str, object] = {"items": ["workbench/tools/demo.py:1-90"]}
    yield Case(
        "补读",
        "read_batch",
        items,
        "[1 ok]\n" + "\n".join(lines),
        (lines[0], lines[2], lines[28], lines[29], lines[-1]),
        markers=("[1 truncated]", "[truncated]"),
    )
    yield Case("已截断补读", "read_batch", items, "[1 truncated]\n" + "\n".join(lines))
    header = "diff --git a/workbench/tools/demo.py b/workbench/tools/demo.py\n"
    condition = " if account.is_active and account.has_permission_to_transfer:"
    delta = "".join(
        f"@@ -{n},3 +{n},3 @@\n"
        + (condition if n == 10 else " # " + "sample " * 12)
        + f"\n-old_{n}\n+new_{n}\n"
        + " # "
        + "example " * 12
        + "\n"
        for n in (10, 40, 70)
    )
    yield Case(
        "差异",
        "git_diff",
        {},
        header + delta,
        (condition, *(row for row in delta.splitlines() if row.startswith(("+", "-")))),
        markers=(header, *(row + "\n" for row in delta.splitlines() if row.startswith("@@"))),
    )
    yield Case("纯变更", "git_diff", {}, header + "@@ -1 +1 @@\n-previous\n+current")
    paths = [f"tests/test_demo_{i}.py::test_recalculation" for i in range(6)]
    yield Case(
        "测试目标", "run_tests", {"path": paths}, ", ".join(paths) + ": 6 passed", (": 6 passed",)
    )
    yield Case("测试失败", "run_tests", {"path": paths}, "1 failed\n" + paths[1], failed=True)
    document = {
        "goal": "检查重复记录",
        "scope": "只读",
        "acceptance": "保留来源字段",
        "locations": [{"item": "backend/sample.py:check@13"}],
        "feasibility": "已阅读项目说明。已完成背景整理。通过来源字段分组查重。"
        "已核对项目结构。已完成初步调查。前提是保留异常记录。",
    }
    for name, doc, facts in (
        ("角色交接", document, ("通过来源字段分组查重。", "前提是保留异常记录。")),
        ("受保护交接", {**document, "feasibility": "禁止写入。缺少授权。"}, ()),
    ):
        text = json.dumps({"document": doc}, ensure_ascii=False, separators=(",", ":"))
        yield Case(name, "handoff", {}, text, facts)


def _line_hits(case: Case, after: str) -> int:
    """完整行按出现次数匹配，不能用一个事实的重复回显抵消另一个缺失事实。"""
    expected = Counter(case.facts)
    if not expected <= Counter(case.text.split("\n")):
        raise ValueError("金标行与合成原文不一致")
    return (expected & Counter(after.split("\n"))).total()


def _retained(case: Case, after: str) -> bool:
    if not case.facts:
        return case.text == after
    if case.tool in ("read_batch", "git_diff"):
        return _line_hits(case, after) == len(case.facts) and all(
            marker in after for marker in case.markers
        )
    if not all(fact in after for fact in case.facts):
        return False
    if case.tool == "handoff":
        original = json.loads(case.text)["document"]
        actual = json.loads(after)["document"]
        original.pop("feasibility")
        actual.pop("feasibility")
        return bool(original == actual)
    if case.tool == "run_tests":
        paths = case.arguments["path"]
        assert isinstance(paths, list)
        shown = after.partition("） ")[2].removesuffix(": 6 passed").split(", ")
        return len(shown) == len(paths) and all(
            value in (paths[i], f"#{i + 1}") for i, value in enumerate(shown)
        )
    return True


def _fact_retention(
    cases: list[Case], results: list[dict[str, object]]
) -> dict[str, dict[str, int | float | None]]:
    """按标注事实数加权。未取得缩短版的正例仅计入应测范围。"""
    summary: dict[str, dict[str, int | float | None]] = {}
    for kind in ("read", "diff", "total"):
        labeled = measured = expected = denominator = hits = 0
        for case, row in zip(cases, results, strict=True):
            if case.tool not in ("read_batch", "git_diff") or not case.facts:
                continue
            if kind != "total" and KINDS[case.tool] != kind:
                continue
            labeled += 1
            expected += len(case.facts)
            count = row.get("retained_facts")
            if type(count) is int:
                measured += 1
                denominator += len(case.facts)
                hits += count
        summary[kind] = {
            "labeled_cases": labeled,
            "measured_cases": measured,
            "expected_facts": expected,
            "measured_facts": denominator,
            "retained_facts": hits,
            "rate": hits / denominator if denominator else None,
        }
    return summary


def _run_case(case: Case, request_id: str) -> str:
    def guard() -> None:
        if not is_request_tracked(request_id):
            raise RuntimeError("评测监测中断")

    if case.tool == "handoff":
        return compact_handoff(json.loads(case.text), request_id)
    reply = (
        _result(case.text, "check_failed", 1, name=case.tool)
        if case.failed
        else _result(case.text, name=case.tool)
    )
    result = compact_reply(Path.cwd(), case.tool, case.arguments, reply, guard)
    return decode_reply(case.tool, result).text


def _evaluate(case: Case, log: Path) -> dict[str, object]:
    with request_context() as request_id:
        log_event("request.started", "合成材料评测开始")
        try:
            after = _run_case(case, request_id)
        except (RuntimeError, ValueError, OSError) as error:
            return {"name": case.name, "status": "error", "error": type(error).__name__}
        events = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        calls = [
            e
            for e in events
            if e.get("request_id") == request_id
            and e["event"].startswith("material.")
            and "elapsed_ms" in e
        ]
        retained = _retained(case, after)
        measured = (
            case.tool in ("read_batch", "git_diff")
            and case.facts
            and len(calls) == 1
            and calls[0]["event"] == f"material.{KINDS[case.tool]}"
            and calls[0].get("status") == "completed"
            and len(after) < len(case.text)
        )
        passed = (
            retained
            and len(calls) == int(bool(case.facts))
            and all(call.get("status") == "completed" for call in calls)
            and (not case.facts or len(after) < len(case.text))
        )
        return {
            "name": case.name,
            "status": "passed" if passed else "failed",
            "retained": retained,
            "retained_facts": _line_hits(case, after) if measured else None,
            "chars_before": len(case.text),
            "chars_after": len(after),
            "calls": len(calls),
            "gemma_tokens": calls[0].get("gemma_tokens") if calls else 0,
            "elapsed_ms": calls[0]["elapsed_ms"] if calls else 0,
        }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", required=True)
    parser.parse_args()
    model = get_assist_llm("retrieval").require_gemma()
    folder = Path("output/tests") / f"materials-{datetime.now():%Y%m%d-%H%M%S}-{uuid4().hex[:6]}"
    folder.mkdir(parents=True)
    report = folder / "README.md"
    report.write_text(
        "# Gemma 合成材料评测\n\n仅检验局部保真与长度。未运行 Codex。\n", encoding="utf-8"
    )
    configure_llm_logging(DevelopmentLogSettings(directory=folder.resolve()))
    try:
        with use_gemma_material(True):
            cases = list(material_cases())
            results = [_evaluate(case, folder / "llm.jsonl") for case in cases]
    finally:
        shutdown_llm_logging()
    retention = _fact_retention(cases, results)
    started = perf_counter()
    history = evaluate_history()
    history.update(name="可信历史", elapsed_ms=round((perf_counter() - started) * 1000))
    results.append(history)
    data = json.dumps(
        {"model": model, "cases": results, "fact_retention": retention},
        ensure_ascii=False,
        indent=2,
    )
    with report.open("a", encoding="utf-8") as output:
        output.write("\n## 关键信息保留率\n\n仅核算合成工具缩短版，未验证真实工作台签收。\n\n")
        for key, label in (("read", "源码"), ("diff", "Git 差异"), ("total", "合计")):
            row = retention[key]
            rate = row["rate"]
            ratio = f"{rate:.1%}" if rate is not None else "未知"
            output.write(
                f"- {label}保留 {row['retained_facts']}/{row['measured_facts']} 条（{ratio}），"
                f"覆盖 {row['measured_cases']}/{row['labeled_cases']} 份、"
                f"{row['measured_facts']}/{row['expected_facts']} 条金标。\n"
            )
        output.write("\n~~~json\n" + data + "\n~~~\n")
    print(report)
    return int(any(row["status"] != "passed" for row in results))


if __name__ == "__main__":
    raise SystemExit(main())
