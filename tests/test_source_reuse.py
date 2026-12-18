"""临时仓库对照逐次执行与串行复用，核对完整回执和实际调用次数。"""

import json
import os
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from workbench.retrieval.code_index import parse_symbols
from workbench.tools import agent_tools, tool_cache
from workbench.tools import source_tools as tools
from workbench.tools.tool_reply import parse_replies
from workbench.tools.tool_scope import read_text, source_scope

_A = "backend/a.py"
_B = "backend/b.py"
_DOC = "README.md"
_CODE = "def target():\n    return 'value1'\ndef other(): return target()\n"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "backend").mkdir()
    (tmp_path / _A).write_text(_CODE, encoding="utf8")
    (tmp_path / _B).write_text("target_id = 'value2'\n", encoding="utf8")
    (tmp_path / _DOC).write_text("# Notes\nExample\n# Other\nEnd\n", encoding="utf8")
    return tmp_path


def _run(
    repo: Path, name: str, **arguments: object
) -> tuple[dict[str, object], tool_cache.ReadObservation]:
    with source_scope(), tool_cache.record_reads() as reads:
        reply = agent_tools._execute(repo, False, name, arguments)
        return reply, reads.observation(manifest_changed=False)


def test_partial_reuse_across_tools_and_nested_groups(repo: Path) -> None:
    items = [_A + ":target", _DOC + "#Notes"]
    query = ["target", "value"]
    calls: list[tuple[str, dict[str, object]]] = [
        ("read_batch", {"items": items}),
        (
            "inspect_code",
            {"query": query, "path": "backend", "items": [*items, _A + ":target@2"]},
        ),
        ("search_code", {"query": query[::-1], "path": _A}),
        ("inspect_code", {"query": query, "path": [_A, _B], "items": items[::-1]}),
    ]
    with (
        patch.object(tools, "read_text", wraps=read_text) as read,
        patch.object(tools, "parse_symbols", wraps=parse_symbols) as parse,
        patch.object(tools, "_select_text", wraps=tools._select_text) as select,
        patch.object(tools, "_match_lines", wraps=tools._match_lines) as search,
    ):
        expected = [_run(repo, name, **args)[0] for name, args in calls]
        assert all(item["success"] for item in expected)
        counters = read, parse, select, search
        assert [c.call_count for c in counters] == [9, 3, 7, 5]
        for counter in counters:
            counter.reset_mock()
        with tools.share_sources():
            actual = []
            counts = []
            for name, args in calls:
                with tools.share_sources():
                    reply, observed = _run(repo, name, **args)
                actual.append(reply)
                counts.append(observed.model_dump(exclude_defaults=True))
        assert actual == expected
        assert [c.call_count for c in counters] == [9, 1, 3, 2]
        assert counts == [
            {},
            {"file_reuses": 2, "section_reuses": 2, "ast_reuses": 1},
            {"file_reuses": 1, "search_reuses": 1},
            {"file_reuses": 3, "section_reuses": 2, "search_reuses": 2},
        ]
        with tools.share_sources():
            assert _run(repo, "read_batch", items=items)[1] == tool_cache.ReadObservation()
            assert parse.call_count == 2


def test_partial_whole_files_and_priority_after_broad_scan(repo: Path) -> None:
    for i in range(8):
        (repo / f"backend/{i}.py").touch()
    expected, _ = _run(repo, "read_batch", items=[_A, _B])
    with tools.share_sources(), patch.object(tools, "_MAX_SOURCES", 2):
        _run(repo, "search_code", query="target", path="backend")
        _run(repo, "read_batch", items=[_A])
        reply, observed = _run(repo, "read_batch", items=[_A, _B])
        assert reply == expected
        assert observed == tool_cache.ReadObservation(file_reuses=1, section_reuses=1)
        _run(repo, "read_batch", items=[_A])
        _run(repo, "read_batch", items=[_DOC])
        _run(repo, "search_code", query="target")
        _, observed = _run(repo, "read_batch", items=[_DOC, _A])
        assert observed == tool_cache.ReadObservation(file_reuses=2, section_reuses=2)


def test_cold_selectors_on_warm_file_do_not_count_as_reuse(repo: Path) -> None:
    with tools.share_sources():
        _run(repo, "search_code", path=_A, query="target")
        items = [_A + ":target", _A + ":other", _A + ":target"]
        reply, observed = _run(repo, "read_batch", items=items)
        assert reply["success"] and observed == tool_cache.ReadObservation(file_reuses=1)
        _, observed = _run(repo, "read_batch", items=items)
        assert observed == tool_cache.ReadObservation(file_reuses=1, section_reuses=1)
        _, observed = _run(repo, "search_code", path=_A, query="target", symbol=True)
        assert observed == tool_cache.ReadObservation(file_reuses=1, ast_reuses=1)


def test_changed_file_and_lost_authorization_never_replay_old_results(repo: Path) -> None:
    path = repo / _A
    original = path.stat()
    items = [_A + ":target", _B + ":1-1"]
    with tools.share_sources():
        _run(repo, "inspect_code", items=items, path="backend", query="value")
        path.write_text(_CODE.replace("value1", "value3"), encoding="utf8")
        os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
        reply, observed = _run(repo, "inspect_code", items=items, path="backend", query="value")
        assert "value3" in str(reply) and "value1" not in str(reply)
        assert observed == tool_cache.ReadObservation(
            file_reuses=1, section_reuses=1, search_reuses=1, changed=True
        )
        (repo / "other.py").hardlink_to(path)
        denied, _ = _run(repo, "inspect_code", items=items, path=_A, query="value")
        assert not denied["success"] and "value3" not in str(denied)
        assert "value2" in str(denied)


def test_unchanged_line_range_on_changed_file_is_partial_not_full(repo: Path) -> None:
    def sandbox(
        executable: str, root: Path, verify: bool, jobs: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        assert not verify
        raw = json.dumps(agent_tools._run_jobs(root, verify, jobs)).encode()
        return parse_replies(raw, jobs, cacheable=agent_tools._CACHEABLE)

    args = {"items": [_A + ":1-1", _A + ":2-2", _A + ":other", _A + ":other@3", _A]}
    path = repo / _A
    original = path.stat()
    with (
        tool_cache.tool_session(),
        tools.share_sources(),
        patch.object(agent_tools, "_sandbox", side_effect=sandbox),
        patch.object(tools, "_select_text", wraps=tools._select_text) as select,
    ):
        first = agent_tools.call_tool("mock", repo, False, "read_batch", args)
        assert first["success"] and select.call_count == 5
        path.write_text(_CODE.replace("value1", "value9"), encoding="utf8")
        os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
        updated = agent_tools.call_tool("mock", repo, False, "read_batch", args)
        assert updated["success"] and "value9" in str(updated) and "value1" not in str(updated)
        # 只有第一行可以直接沿用。即使源码文本未变，也须重算符号和定位提示。
        assert select.call_count == 9
        assert tool_cache.read_stats() == tool_cache.ReadStats(cold=1, partial=1, section_reuses=1)
        assert tool_cache.read_counts() == (0, 2)
        path.write_text("# moved\n" + _CODE, encoding="utf8")
        moved = agent_tools.call_tool("mock", repo, False, "read_batch", args)
        assert moved["success"] and "1: # moved" in str(moved) and select.call_count == 14
        assert tool_cache.read_stats() == tool_cache.ReadStats(
            cold=1, partial=1, changed=1, section_reuses=1
        )
        (repo / "outside.py").hardlink_to(path)
        denied = agent_tools.call_tool("mock", repo, False, "read_batch", args)
        assert not denied["success"] and "value1" not in str(denied)


def test_changed_ranges_observe_end_of_file_and_content_dependent_selectors(repo: Path) -> None:
    items = [_DOC + ":2-99", _DOC + "#Notes", _DOC]
    with tools.share_sources():
        _run(repo, "inspect_code", items=items, query="Example", path=_DOC)
        (repo / _DOC).write_text("# Notes\nExample\n# Other\nEnd\nextra\n", encoding="utf8")
        current, counts = _run(repo, "inspect_code", items=items, query="Example", path=_DOC)
        assert "5: extra" in str(current) and counts == tool_cache.ReadObservation(changed=True)
        (repo / _DOC).write_text("# Notes\nExample\n", encoding="utf8")
        current, counts = _run(repo, "inspect_code", items=items, query="Example", path=_DOC)
        assert "extra" not in str(current) and counts == tool_cache.ReadObservation(changed=True)
        (repo / _DOC).write_text("# Header\nExample\n", encoding="utf8")
        current, counts = _run(repo, "inspect_code", items=items, query="Example", path=_DOC)
        assert "[3 empty]" in str(current)
        assert counts == tool_cache.ReadObservation(
            changed=True, section_reuses=1, retained_ranges=1
        )


def test_cross_version_reuse_requires_bounded_matching_counts() -> None:
    for observed in (
        dict(section_reuses=1, retained_ranges=1),
        dict(section_reuses=1, retained_ranges=2, changed=True),
        dict(section_reuses=9, retained_ranges=9, changed=True),
        dict(section_reuses=1, search_reuses=1, retained_ranges=1, changed=True),
    ):
        with pytest.raises(ValueError):
            tool_cache.ReadObservation.model_validate(observed)


def test_scoped_pairs_neighbors_and_whole_word_remain_distinct(repo: Path) -> None:
    with tools.share_sources():
        _run(repo, "search_code", query="target", path=[_A, _B])
        reply, observed = _run(
            repo, "search_code", query=["target", "missing"], path=[_A, _B], paired=True
        )
        assert _A in str(reply) and _B not in str(reply) and observed.search_reuses == 1
        for options in ({"whole_word": True}, {"context_lines": 1}):
            _, observed = _run(repo, "search_code", query="target", path="backend", **options)
            assert observed.search_reuses == 0
        empty, observed = _run(repo, "search_code", query="target", path=_B, whole_word=True)
        assert "target_id" not in str(empty) and observed.search_reuses == 1


def test_scan_limits_and_interrupted_search_keep_full_file_semantics(repo: Path) -> None:
    with tools.share_sources():
        with patch.object(tools, "_MAX_MATCH_CHARS", 39):
            reply, _ = _run(repo, "search_code", path=_A, query="target")
            assert "truncated" in str(reply) and "other" not in str(reply)
        complete, observed = _run(repo, "search_code", path=_A, query="target")
        assert "other" in str(complete) and observed.search_reuses == 0
        with patch.object(tools, "_MAX_CHARS", 1):
            failed, _ = _run(repo, "search_code", path=_A, query="target")
            assert not failed["success"] and "scan_limit" in str(failed)
        with patch.object(tools, "_MAX_MATCH_CHARS", 39):
            assert _run(repo, "search_code", path=_A, query="target")[0] == reply


def test_section_budget_recomputed_when_combining_and_splitting(repo: Path) -> None:
    (repo / _DOC).write_text("# Notes\n" + "sample\n" * 460 + "end\n", encoding="utf8")
    item = _DOC + "#Notes"
    expected, _ = _run(repo, "read_batch", items=[item])
    combined, _ = _run(repo, "inspect_code", items=[item], query="sample", path=_DOC)
    assert "truncated" in str(combined) and "462: end" in str(combined)
    with tools.share_sources():
        first, _ = _run(repo, "read_batch", items=[item])
        assert first == expected and "end" in str(first)
        second, counts = _run(repo, "inspect_code", items=[item], query="sample", path=_DOC)
        assert second == combined and counts.section_reuses == 1
        third, counts = _run(repo, "read_batch", items=[item])
        assert third == first and counts.section_reuses == 1


def test_oversized_sensitive_and_failed_results_not_saved(repo: Path) -> None:
    (repo / _A).write_text("def bad(:\n", encoding="utf8")
    (repo / _B).write_text("password = 'dummy'\n", encoding="utf8")
    (repo / _DOC).write_text("# Long\n" + "sample\n" * 1400, encoding="utf8")
    with (
        tools.share_sources(),
        patch.object(tools, "parse_symbols", wraps=parse_symbols) as parse,
    ):
        for _ in range(2):
            failed, observed = _run(repo, "read_batch", items=[_A + ":bad"])
            assert "parse_failed" in str(failed) and not observed.ast_reuses
            for path, query, selector, label in (
                (_B, "password", ":1-1", "redacted"),
                (_DOC, "sample", "#Long", "truncated"),
            ):
                reply, observed = _run(
                    repo, "inspect_code", items=[path + selector], query=query, path=path
                )
                assert label in str(reply) and "dummy" not in str(reply)
                assert not observed.section_reuses and not observed.search_reuses
        assert parse.call_count == 2


def test_limits_per_file_and_large_revision_invalidation(repo: Path) -> None:
    with tools.share_sources(), patch.object(tools, "_MAX_PER_SOURCE", 1):
        for query, item in (("target", ":target"), ("other", ":other"), ("target", ":target")):
            _, observed = _run(repo, "inspect_code", path=_A, items=[_A + item], query=query)
            assert not observed.section_reuses and not observed.search_reuses
        (repo / _A).write_text(_CODE + "#" * (64 * 1024), encoding="utf8")
        assert _run(repo, "read_batch", items=[_A + ":target"])[1].changed
        (repo / _A).write_text(_CODE, encoding="utf8")
        _, observed = _run(repo, "read_batch", items=[_A + ":target"])
        assert observed == tool_cache.ReadObservation()
