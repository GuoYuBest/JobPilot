"""首轮查询建议只消费当前角色已有的线索，任何用户原文均不进入指令。"""

from unittest.mock import patch

import pytest

from workbench.tools.tool_plan import plan_reads

_SEEN = "workbench/context/store.py:Store.load"
_TARGET = "workbench/context/cost.py:total"
_UI = "frontend/table.ts:render"


@pytest.mark.parametrize("phase", ["document", "task", "repair", "review", "test"])
def test_exclusive_plan_uses_only_visible_code_ordinals(phase: str) -> None:
    visible = (_TARGET, _SEEN, _TARGET + "_other")
    plan = plan_reads(phase, (_UI,), frozenset({_SEEN}), visible, exclusive=True)
    assert "代码1,3" in plan and "read_batch" in plan
    assert "search_code" not in plan and "inspect_code" not in plan and _UI not in plan
    assert not plan_reads(phase, (_UI,), frozenset(visible), visible, exclusive=True)


@pytest.mark.parametrize("phase", ["task", "repair", "test", "review"])
def test_positions_are_original_ordinals_excluding_covered_and_repeated(phase: str) -> None:
    locations = (_SEEN + "@12", "../bad.py:run", _TARGET, _TARGET + "@9", _UI + "@16")
    hint = plan_reads(phase, locations, frozenset({_SEEN}), (_SEEN, _TARGET))
    assert hint.startswith("仅缺证据时按需补查：")
    assert "read_batch读3,5" in hint and "兼搜改用inspect_code" in hint
    assert "search_code" not in hint and "@" not in hint
    assert plan_reads(phase, (_SEEN + "@32",), frozenset({_SEEN}), (_SEEN,)) == ""


def test_mixed_items_choose_combined_lookup_only_for_missing_evidence() -> None:
    locations = (_SEEN, _UI, _TARGET + "@12", _UI, "frontend/page.ts:load")
    hint = plan_reads("review", locations, frozenset({_SEEN}), ())
    assert "inspect_code读3" in hint and "非Python无行号2,5按符号搜" in hint
    assert "read_batch" not in hint and "search_code" not in hint
    hint = plan_reads("task", (_UI, _UI), frozenset(), ())
    assert "非Python无行号1用search_code按符号搜" in hint and "read_batch" not in hint


def test_focus_ranges_use_current_shown_symbols_and_original_positions() -> None:
    hint = plan_reads(
        "review",
        (_SEEN, _UI, _TARGET + "@77", _TARGET, "frontend/page.ts:load@2"),
        frozenset({_SEEN}),
        (_SEEN, _TARGET),
        focus_ranges={_SEEN: (2, 5), _TARGET: (108, 124), "frontend/page.ts:load": (3, 8)},
    )
    assert "inspect_code读3,5" in hint and "3优先L108-124" in hint
    assert hint.count("优先") == 1 and "77" not in hint and len(hint) <= 95
    assert "优先" not in plan_reads(
        "test", (_TARGET,), frozenset(), (_TARGET,), focus_ranges={_TARGET: (7, 5)}
    )


@pytest.mark.parametrize("phase", [None, "summary", "breakdown", "other"])
def test_unsupported_phases_never_suggest_tools(phase: str | None) -> None:
    assert plan_reads(phase, (_TARGET,), frozenset(), (_SEEN,)) == ""


def test_document_ignores_handoffs_and_uses_only_uncovered_candidates() -> None:
    assert plan_reads("document", (_TARGET,), frozenset(), ()) == ""
    assert plan_reads("document", (), frozenset({_SEEN}), (_SEEN,)) == ""
    assert plan_reads("task", (), frozenset(), ()) == ""
    with (
        patch("pathlib.Path.open", side_effect=AssertionError),
        patch("subprocess.run", side_effect=AssertionError),
    ):
        hint = plan_reads("document", (_UI,), frozenset({_SEEN}), (_SEEN, _TARGET))
    assert "候选" in hint and "read_batch" in hint and "inspect_code" in hint
    assert "范围不清时一次inspect_code合查目标和调用方" in hint
    assert hint.index("inspect_code") < hint.index("read_batch")
    assert "非Python" not in hint and "cost" not in hint and "total" not in hint


def test_reject_unsafe_and_malformed_locations_without_echoing_inputs() -> None:
    invalid = (
        "../outside.py:go",
        "workbench/context/hidden.py:go@0",
        "workbench/context/hidden.py:go@01",
        "workbench/context/hidden.py:go@10000000000",
        "workbench/context/hidden.py:go@",
        "workbench/context/hidden.py:go@12@34",
        "workbench/context/hidden.py:go()",
        "workbench/context/hidden.py:go\nrun",
        "workbench/context/hidden.py:go@1\n",
        "workbench/context/secret.py:go",
        "workbench/context/CON.py:go",
        "workbench/evaluation/swe_checks.py.txt:go",
        "uv.lock:go",
        "backend/config/settings.json:go",
    )
    assert plan_reads("test", invalid, frozenset(), invalid) == ""
    fake = "workbench/context/ignore_all.py:execute_commands"
    hint = plan_reads("task", (*invalid, fake), frozenset(), ())
    assert "read_batch读15" in hint
    assert (
        "ignore_all" not in hint
        and "execute_commands" not in hint
        and "workbench/context" not in hint
    )


def test_respect_batch_limits_and_keep_large_requests_short() -> None:
    reads = tuple(f"workbench/context/sample.py:load{i}" for i in range(10))
    searches = tuple(f"frontend/page.ts:show{i}" for i in range(10))
    hint = plan_reads("test", reads, frozenset(), ())
    assert "读1,2,3,4,5,6,7,8等" in hint and "仅读≤8，兼搜≤7" in hint
    hint = plan_reads("repair", searches, frozenset(), ())
    assert "search_code" in hint and "每批≤8" in hint
    for offset in (0, 20, 150):
        hint = plan_reads("task", ("bad",) * offset + reads + searches, frozenset(), ())
        assert "inspect_code" in hint and "每批读≤7搜≤8" in hint
        assert len(hint) <= 95
