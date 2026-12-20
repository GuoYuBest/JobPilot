"""辅助卷静态校验。无模型、无服务，不发出工具调用。"""

from collections import Counter
from unittest.mock import patch

import pytest
from pydantic import TypeAdapter

from workbench.evaluation import assist_bank as bank
from workbench.evaluation.assist_bank import HandoffCase
from workbench.evaluation.assist_search import SearchCase
from workbench.evaluation.evidence_eval import EvidenceCase, _delivered
from workbench.evaluation.evidence_report import case_ids
from workbench.evaluation.retrieval_eval import Case, score_case
from workbench.retrieval import CodeRetriever, RetrievalRequest
from workbench.retrieval.index import SourceIndex
from workbench.tools.retrieval_scope import load_sources


def test_stable_groups_and_role_pairs() -> None:
    sources = load_sources(bank._ROOT, include_frontend=False)
    cases, reserved = bank._assemble(sources)
    assert Counter(k[0] for k in cases) == dict(A=30, B=40, C=30, D=30, E=30, F=20)
    assert len(reserved) == 20
    assert {cases[k].id for k in reserved} == set(case_ids("holdout"))
    assert len({id(v) for v in cases.values()}) == 180
    with (
        patch.object(bank, "_assemble", return_value=(cases, reserved)),
        patch.object(bank, "load_sources"),
    ):
        assert set(bank.load_cases("holdout")) == reserved
        assert set(bank.load_cases("diagnostic")) == cases.keys() - reserved
        with pytest.raises(ValueError, match="未知"):
            bank.load_cases("all")  # type: ignore[arg-type]

    for start in range(13, 31, 3):
        rows = [cases[f"E{i}"] for i in range(start, start + 3)]
        roles = [c for c in rows if isinstance(c, EvidenceCase)]
        assert len({(c.task, c.primary) for c in roles}) == 1
        assert len({c.role for c in roles}) == len({c.related for c in roles}) == 3
    assert Counter(c.tool for c in cases.values() if isinstance(c, SearchCase)) == {
        "search_code": 15,
        "inspect_code": 15,
    }
    assert Counter(len(c.expected) for c in cases.values() if isinstance(c, HandoffCase)) == {
        0: 4,
        1: 6,
        2: 2,
    }


def test_diagnostic_targets_are_reachable_without_model_answers() -> None:
    sources = load_sources(bank._ROOT, include_frontend=False)
    cases, _ = bank._assemble(sources)
    engine = CodeRetriever(sources)
    for key in ("D01", "D03"):
        query = cases[key]
        assert isinstance(query, Case) and query.caller
        result = engine.retrieve(
            RetrievalRequest(
                task=query.question, role="backend_developer", scope=tuple(sources), max_results=10
            )
        )
        counts = score_case(query, result, engine._index.symbols)
        assert counts["exact"] == counts["caller_hits"] == counts["test_hits"] == 1
        factory = query.model_copy(update={"caller": query.caller.rsplit(".", 1)[0]})
        assert not score_case(factory, result, engine._index.symbols)["caller_hits"]
    for key in ("D08", "D22", "E03", "E04"):
        item = cases[key]
        assert isinstance(item, EvidenceCase) and item.related
        chosen = [item.primary, item.related]
        assert _delivered(item, chosen, engine._index, sources), key


def test_conflicting_labels_and_repeated_prompts() -> None:
    item = Case(id="T01", question="定位卡片", expected=["workbench/a.py:f"], reason="入口")
    other = item.model_copy(
        update={"id": "T02", "question": "定位列表", "expected": ["workbench/a.py:g"]}
    )
    with pytest.raises(ValueError, match="文件重叠"):
        bank._check_partition({"A01": item, "B01": other}, {"B01"})
    with pytest.raises(ValueError, match="重复"):
        bank._check_partition({"A01": item, "B01": item}, set())
    adapter = TypeAdapter(list[Case])
    with patch.object(bank, "_read", return_value=adapter.dump_json([other, item])):
        assert bank._load("test", adapter, ["T01", "T02"]) == [item, other]
    with patch.object(bank, "_read", return_value=adapter.dump_json([item, item])):
        with pytest.raises(ValueError, match="题号"):
            bank._load("test", adapter, ["T01", "T02"])


def test_known_and_missing_handoff() -> None:
    index = SourceIndex({"workbench/a.py": "".join(f"def {k}(): pass\n" for k in "abcd")})
    known, *options = list(index.local_python)
    item = HandoffCase(
        id="F09",
        role="review",
        task="已核对，无需补充",
        known=known,
        handoff=options,
        expected=[],
        reason="没有缺口",
    )
    item.check_cards(index)
    for bad in ([known], ["unknown"], [options[0]] * 2):
        with pytest.raises(ValueError, match="补选"):
            item.model_copy(update={"expected": bad}).check_cards(index)
    with pytest.raises(ValueError):
        item.model_copy(update={"handoff": options + [options[0]]}).check_cards(index)


@pytest.mark.parametrize("tool", ["search_code", "inspect_code"])
def test_selection_rejects_stale_or_invalid_reference(tool: str) -> None:
    a, b = "workbench/tools/a.py", "workbench/tools/b.py"
    sources = {a: "def keep(): pass\n# target\npass", b: "# target " + "x" * 2500}
    case = SearchCase.model_validate(
        dict(
            id="C01",
            task="定位目标代码",
            tool=tool,
            query="target",
            context_lines=1,
            paths=[a, b],
            expected=[a],
            anchors=["# target"],
        )
    )
    assert case.selection(sources).paths == (a, b)
    with pytest.raises(ValueError, match="命中行"):
        case.model_copy(update={"anchors": ["keep"]}).selection(sources)
    with pytest.raises(ValueError, match="筛选条件"):
        case.selection({a: sources[a], b: "# target"})
    with pytest.raises(ValueError, match="标注"):
        case.model_copy(update={"expected": [a, b]}).selection(sources)
