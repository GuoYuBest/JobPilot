"""等价检索只复用已复核的结果，不改变原始工具请求或错误语义。"""

import json
import os
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from workbench.agents import Role
from workbench.retrieval.code_index import parse_symbols
from workbench.tools import agent_tools, source_tools, tool_cache, tool_scope
from workbench.tools.execution_evidence import collect_evidence
from workbench.tools.file_snapshot import read_snapshot
from workbench.tools.tool_reply import parse_replies


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend/sample.py").write_text("class Item:\n    count = 1\n", encoding="utf8")
    (tmp_path / "README.md").write_text("sample\n", encoding="utf8")
    return tmp_path


def _worker(
    executable: str, root: Path, verify: bool, jobs: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    assert not verify
    raw = json.dumps(agent_tools._run_jobs(root, verify, jobs), ensure_ascii=False).encode()
    return parse_replies(raw, jobs, cacheable=agent_tools._CACHEABLE)


def test_scope_and_partial_read_accounting(repo: Path) -> None:
    path = "backend/sample.py"

    def search(scope: str) -> dict[str, object]:
        return agent_tools.call_tool(
            "codex", repo, False, "search_code", {"query": "count", "path": scope}
        )

    with (
        tool_cache.tool_session(),
        source_tools.share_sources(),
        patch.object(agent_tools, "_sandbox", side_effect=_worker),
    ):
        first = search("backend")
        (repo / "a.py").write_text("count = 2", encoding="utf8")
        assert search("backend") is first
        (repo / "backend/a.py").write_text("count = 3", encoding="utf8")
        expanded = search("backend")
        assert "count = 3" in str(expanded) and "count = 2" not in str(expanded)
        assert tool_cache.read_stats() == tool_cache.ReadStats(
            cold=1, full=1, partial=1, manifest_changes=1, file_reuses=1, search_reuses=1
        )
        before = tool_cache.read_stats()
        assert before is not None
        assert agent_tools.call_tool("codex", repo, False, "read_batch", {"items": [path]})[
            "success"
        ]
        (repo / path).write_text("count = 4", encoding="utf8")
        assert "count = 4" in str(search("backend"))
        assert "count = 4" in str(search(path))
        (repo / path).unlink()
        assert not agent_tools.call_tool("codex", repo, False, "read_batch", {"items": [path]})[
            "success"
        ]
        after = tool_cache.read_stats()
        assert after is not None
        assert after.delta(before) == tool_cache.ReadStats(
            partial=2, uncovered=1, failed=1, file_reuses=3, search_reuses=2
        )
        assert tool_cache.read_counts() == (1, 7)
        assert tool_cache.read_quality() == tool_cache.ReadQuality(
            observed=6, repeated=3, truncated=0, complete=6
        )
    assert tool_cache.read_stats() is None
    assert tool_cache.read_quality() is None


def test_quality_counts_empty_and_truncated_per_request(repo: Path) -> None:
    (repo / "README.md").write_text("x" * 9000, encoding="utf8")
    with tool_cache.tool_session(), patch.object(agent_tools, "_sandbox", side_effect=_worker):
        for _ in range(2):
            assert _batch(repo, "README.md")["success"]
        assert agent_tools.call_tool("codex", repo, False, "search_code", {"query": "absent"})[
            "success"
        ]
        assert agent_tools.call_tool("codex", repo, False, "search_files", {"pattern": "*.md"})[
            "success"
        ]
        assert tool_cache.read_quality() == tool_cache.ReadQuality(
            observed=3, repeated=1, truncated=2, complete=0
        )
        with tool_cache.tool_session():
            assert _batch(repo, "README.md")["success"]
            assert tool_cache.read_quality() == tool_cache.ReadQuality(
                observed=1, repeated=0, truncated=1, complete=0
            )


def test_role_batch_replay(repo: Path) -> None:
    """同一组原始请求与逐项独立执行对照，复查每份回执及调度计量。"""
    path = "backend/sample.py"
    read = ("read_batch", {"items": [path + ":Item"]})
    inspect = ("inspect_code", {"items": [path + ":Item@1"], "query": "count", "path": path})
    first: list[tuple[str, object]] = [
        read,
        ("read_batch", {"items": [r".\backend\sample.py:Item"]}),
        inspect,
        ("search_code", {"query": "Item", "symbol": True, "path": path}),
        ("read_batch", {"items": [path + ":2-2"]}),
    ]
    second: list[tuple[str, object]] = [
        ("read_batch", {"items": ["backend/./sample.py:Item"]}),
        (
            "inspect_code",
            {
                "items": ["./backend/sample.py:Item@1"],
                "query": "count",
                "path": "./backend/sample.py",
            },
        ),
    ]
    requests = [*first, *second]
    for role, calls in ((Role.PROJECT_MANAGER, first), (Role.CODE_REVIEWER, second)):
        namespace: dict[str, Any] = agent_tools.tool_specs(False, role)[0]
        allowed = {tool["name"] for tool in namespace["tools"]}
        assert all(agent_tools.resolve_fork_tool(*call, allowed) == call for call in calls)
    with patch.object(agent_tools, "_sandbox", side_effect=_worker):
        expected = [agent_tools.call_tool("codex", repo, False, *call) for call in requests]
    assert all(reply["success"] for reply in expected)
    with (
        tool_cache.tool_session(),
        patch.object(agent_tools, "_sandbox", side_effect=_worker) as sandbox,
        patch.object(source_tools, "parse_symbols", wraps=parse_symbols) as parse,
        patch.object(tool_scope, "read_snapshot", wraps=read_snapshot) as snapshot,
        patch.object(agent_tools, "_execute", wraps=agent_tools._execute) as execute,
    ):
        results = [
            reply
            for calls in (first, second)
            for reply in agent_tools.call_read_batch("codex", repo, calls)
        ]
        assert results == expected
        jobs = [len(call.args[-1]) for call in sandbox.call_args_list]
        assert jobs == [4, 2]
        assert (execute.call_count, snapshot.call_count, parse.call_count) == (4, 6, 1)
        assert tool_cache.read_counts() == (3, 7)
        assert tool_cache.read_quality() == tool_cache.ReadQuality(
            observed=7, repeated=3, truncated=0, complete=7
        )


def test_reparse_same_size_change_within_a_batch_and_reset_afterward(repo: Path) -> None:
    path = repo / "backend/sample.py"
    original = path.stat()
    calls: list[tuple[str, object]] = [
        ("read_batch", {"items": ["backend/sample.py:Item"]}),
        ("search_code", {"query": "Item", "path": "backend/sample.py", "symbol": True}),
    ]
    execute = agent_tools._execute

    def change(root: Path, verify: bool, name: str, args: dict[str, Any]) -> dict[str, object]:
        result = execute(root, verify, name, args)
        if name == "read_batch":
            path.write_text("class Item:\n    count = 2\n", encoding="utf8")
            os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
        return result

    with (
        patch.object(agent_tools, "_sandbox", side_effect=_worker),
        patch.object(source_tools, "parse_symbols", wraps=parse_symbols) as parse,
        patch.object(agent_tools, "_execute", side_effect=change),
    ):
        first, second = agent_tools.call_read_batch("codex", repo, calls)
        assert "count = 1" in str(first) and "count = 2" in str(second)
        assert parse.call_count == 2
        assert agent_tools.call_tool("codex", repo, False, *calls[1]) == second
        assert parse.call_count == 3


def test_aliases_keep_order_selectors_and_authorization(repo: Path) -> None:
    sample = "backend/sample.py"
    (repo / "README.md").write_text("# A/B\nfirst\n# A\\B\nsecond\n", encoding="utf8")
    calls: list[tuple[str, object]] = [
        ("read_batch", {"items": ["README.md#A/B", sample + ":Item@1"]}),
        ("read_batch", {"items": [r".\README.md#A/B", str(repo / sample) + ":Item@1"]}),
        ("read_batch", {"items": [r"README.md#A\B", sample + ":Item@1"]}),
        ("read_batch", {"items": [sample + ":Item@1", "README.md#A/B"]}),
        ("read_batch", {"items": ["README.md#A/B", sample + ":Item@0"]}),
        ("read_batch", {"items": ["README.md#A/B", "backend/../" + sample + ":Item@1"]}),
    ]
    with tool_cache.tool_session(), patch.object(agent_tools, "_sandbox", side_effect=_worker):
        first, same, heading, reversed_items, bad_line, invalid = agent_tools.call_read_batch(
            "codex", repo, calls
        )
        assert first is same and "first" in str(first)
        assert "second" in str(heading) and reversed_items != first
        assert "invalid_arguments" in str(bad_line) and "invalid_path" in str(invalid)
        assert tool_cache.read_counts() == (1, 6)
        (repo / "copy.py").hardlink_to(repo / sample)
        assert not agent_tools.call_tool("codex", repo, False, *calls[1])["success"]
        assert tool_cache.read_counts() == (1, 7)


def _batch(root: Path, *items: str) -> dict[str, object]:
    return agent_tools.call_tool("codex", root, False, "read_batch", {"items": list(items)})


def test_reordered_reads_rebuild_full_replies_and_recheck_only_requested_paths(repo: Path) -> None:
    path = "backend/sample.py"
    (repo / "README.md").write_text("Header\n[2 ok]\nnot a label\n", encoding="utf8")
    calls = [
        ["README.md", path + ":Item"],
        [path + ":Item", "README.md"],
        [path + ":2-2"],
        ["README.md:1-3"],
        [path + ":1-2", path + ":2-2", path + ":2-2"],
    ]
    with patch.object(agent_tools, "_sandbox", side_effect=_worker):
        expected = [_batch(repo, *items) for items in calls]
    assert all(item["success"] for item in expected)
    with (
        tool_cache.tool_session(),
        patch.object(agent_tools, "_sandbox", side_effect=_worker) as worker,
        patch.object(agent_tools, "_execute", wraps=agent_tools._execute) as execute,
        patch.object(tool_scope, "read_snapshot", wraps=read_snapshot) as snapshot,
        patch.object(source_tools, "parse_symbols", wraps=parse_symbols) as parse,
    ):
        actual = [_batch(repo, *items) for items in calls]
        assert actual == expected
        assert worker.call_count == 5 and execute.call_count == parse.call_count == 1
        assert [c.args[0].name for c in snapshot.call_args_list] == [
            "README.md",
            "sample.py",
            "README.md",
            "sample.py",
            "sample.py",
            "README.md",
            "sample.py",
        ]
        assert "not a label" not in str(worker.call_args_list)
        assert "count = 1" not in str(worker.call_args_list)
        assert tool_cache.read_counts() == (4, 5)
        # 同一新参数下一次仍能由现有驱动按回执对象识别，不把重排误认为同一份正文。
        assert actual[0] is not actual[1] and _batch(repo, *calls[1]) is actual[1]


def test_newer_batch_refreshes_prior_exact_selector_and_rechecks_content(repo: Path) -> None:
    source = repo / "backend/sample.py"
    item = "backend/sample.py:2-2"
    original = source.stat()
    with (
        tool_cache.tool_session(),
        patch.object(agent_tools, "_sandbox", side_effect=_worker) as sandbox,
        patch.object(agent_tools, "_execute", wraps=agent_tools._execute) as execute,
    ):
        first = _batch(repo, item)
        assert "count = 1" in str(first)
        source.write_text("class Item:\n    count = 2\n", encoding="utf8")
        os.utime(source, ns=(original.st_atime_ns, original.st_mtime_ns))
        _batch(repo, "backend/sample.py:Item", "README.md")
        second = _batch(repo, item)
        assert "count = 2" in str(second) and _batch(repo, item) is second
        assert execute.call_count == 2 and sandbox.call_count == 4
        assert tool_cache.read_counts() == (2, 4)
        source.write_text("class Item:\n    count = 3\n", encoding="utf8")
        assert "count = 3" in str(_batch(repo, item))
        assert execute.call_count == 3 and sandbox.call_count == 5
        source.unlink()
        assert not _batch(repo, item)["success"]


def test_full_cache_replaces_oldest_entry_and_its_batch(repo: Path) -> None:
    with tool_cache.tool_session(), patch.object(agent_tools, "_sandbox", side_effect=_worker):
        _batch(repo, "backend/sample.py:Item")
        cache = tool_cache.current_cache()
        assert cache and len(cache.batches) == 1
        oldest = next(iter(cache))
        for i in range(63):
            cache.remember(bytes([i]), {}, {})
        latest = _batch(repo, "README.md")
        assert _batch(repo, "README.md") is latest
        assert oldest not in cache and oldest not in cache.batches
        assert len(cache) == 64 and len(cache.batches) == 1


def test_overlap_uses_actual_ranges_and_verified_replays(repo: Path) -> None:
    path = repo / "README.md"
    path.write_text("one\ntwo\nthree\nfour\nfive\nsix\n", encoding="utf8")
    with (
        tool_cache.measure_overlap() as sample,
        tool_cache.tool_session(),
        patch.object(agent_tools, "_sandbox", side_effect=_worker),
    ):
        with collect_evidence(Role.BACKEND_DEVELOPER):
            _batch(repo, "README.md:1-3")
            _batch(repo, "README.md:3-5")
            _batch(repo, "README.md:2-4")  # 由两份缓存重组。
        assert sample.snapshot() == tool_cache.ReadOverlap(lines=9, overlap=4)
        with collect_evidence(Role.TEST_ENGINEER):
            _batch(repo, "./README.md:2-4")
            _batch(repo, "README.md:4-99")  # 文件只有六行。
        assert sample.snapshot() == tool_cache.ReadOverlap(lines=15, overlap=9, cross_role=5)
        with collect_evidence(Role.CODE_REVIEWER):
            _batch(repo, "README.md:1-3")
            path.write_text("one\ntwo\nthree\nfour\nfive\nchanged\n", encoding="utf8")
            _batch(repo, "README.md:1-3")  # 目标三行相同，整个文件已换版。
        assert tool_cache.read_counts() == (3, 7)
    assert sample.snapshot().model_dump() == {"lines": 21, "overlap": 12, "cross_role": 8}
    assert tool_cache.current_overlap() is None


def test_overlap_ignores_unverified_or_implicit_ranges(repo: Path) -> None:
    with (
        tool_cache.measure_overlap() as sample,
        tool_cache.tool_session(),
        patch.object(agent_tools, "_sandbox", side_effect=_worker),
    ):
        _batch(repo, "backend/sample.py:Item", "README.md")
        _batch(repo, "backend/sample.py:1-2", "backend/sample.py:1-1")  # 折叠为引用。
        _batch(repo, "README.md:1-1", "missing.py:1-2")
        _batch(repo, "README.md:2-3")
        (repo / "README.md").write_text("long line" * 1000 + "\nend", encoding="utf8")
        _batch(repo, "README.md:1-2")
        assert sample.snapshot() == tool_cache.ReadOverlap()
        query = ("read_batch", {"items": ["backend/sample.py:1-2"]})
        agent_tools.call_read_batch("codex", repo, [query, query])
        with collect_evidence(Role.TEST_ENGINEER):
            _batch(repo, "backend/sample.py:1-2")
        # 未绑定角色的调用保留区间统计，不能推定为另一角色。
        assert sample.snapshot() == tool_cache.ReadOverlap(lines=6, overlap=4)
        with pytest.raises(ValueError):
            tool_cache.ReadOverlap(lines=2, overlap=1, cross_role=2)


def test_overlap_separates_identical_files_and_rejects_missing_rows(repo: Path) -> None:
    (repo / "backend/other.py").write_bytes((repo / "backend/sample.py").read_bytes())
    with (
        tool_cache.measure_overlap() as sample,
        tool_cache.tool_session(),
        patch.object(agent_tools, "_sandbox", side_effect=_worker),
    ):
        with collect_evidence(Role.TEST_ENGINEER):
            _batch(repo, "backend/sample.py:1-2")
        with collect_evidence(Role.CODE_REVIEWER):
            _batch(repo, "backend/other.py:1-2")
        assert sample.snapshot() == tool_cache.ReadOverlap(lines=4)
    invalid = tool_cache.Part("a" * 64, ("backend/sample.py", ":", "1-3"), "1: one\n3: three")
    assert source_tools.verified_ranges(repo, [invalid]) == []


def test_join_only_fully_covered_intervals_of_the_same_snapshot(repo: Path) -> None:
    path = repo / "README.md"
    path.write_text("one\ntwo\nthree\nfour\nfive\nsix\n", encoding="utf8")
    with (
        tool_cache.tool_session(),
        patch.object(agent_tools, "_sandbox", side_effect=_worker) as worker,
    ):
        _batch(repo, "README.md:1-3")
        _batch(repo, "README.md:3-5")
        assert "4: four" in str(_batch(repo, "README.md:2-4"))
        assert tool_cache.read_counts() == (1, 3)
        # 片段重组可完整命中缓存，三次的请求范围仍然不同。
        assert tool_cache.read_quality() == tool_cache.ReadQuality(
            observed=3, repeated=0, truncated=0, complete=3
        )
        assert "6: six" in str(_batch(repo, "README.md:4-7"))
        assert "stamp" not in worker.call_args.args[-1][0]
        assert "invalid_arguments" in str(_batch(repo, "README.md:3-2"))
        assert "out_of_range" in str(_batch(repo, "README.md:7-7"))
        assert "invalid_path" in str(_batch(repo, "backend/../README.md:1-2"))
        assert tool_cache.read_counts() == (1, 7)

        original = path.stat()
        path.write_text("new\ntwo\nthree\nfour\nfive\nsix\n", encoding="utf8")
        os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
        assert "1: new" in str(_batch(repo, "README.md:1-2"))
        assert "1: new" in str(_batch(repo, "README.md:1-4"))
        assert "stamp" not in worker.call_args.args[-1][0]
        (repo / "added.py").touch()
        assert "1: new" in str(_batch(repo, "README.md:1-1"))
        assert tool_cache.read_counts() == (2, 10)
        (repo / "copy.py").hardlink_to(path)
        assert not _batch(repo, "README.md:1-3")["success"]


@pytest.mark.parametrize("text", ["api_key = 'fake'\nsafe", "safe\n" + "x" * 9000])
def test_partial_hidden_or_truncated_sections_never_supply_a_new_range(
    repo: Path, text: str
) -> None:
    (repo / "README.md").write_text(text, encoding="utf8")
    with tool_cache.tool_session(), patch.object(agent_tools, "_sandbox", side_effect=_worker):
        assert "fake" not in str(_batch(repo, "README.md"))
        assert "fake" not in str(_batch(repo, "README.md:1-1"))
        assert tool_cache.read_counts() == (0, 2)


def test_reordered_ranges_do_not_cross_roots_or_sessions(
    repo: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    second = tmp_path_factory.mktemp("other")
    subprocess.run(["git", "init", "-q"], cwd=second, check=True)
    (second / "README.md").write_text("sample\n", encoding="utf8")
    with tool_cache.tool_session(), patch.object(agent_tools, "_sandbox", side_effect=_worker):
        _batch(repo, "README.md")
        _batch(second, "README.md:1-1")
        assert tool_cache.read_counts() == (0, 2)
        with tool_cache.tool_session():
            _batch(repo, "README.md:1-1")
            assert tool_cache.read_counts() == (0, 1)


def test_worker_checks_requested_paths_before_reuse(repo: Path) -> None:
    job = {"name": "read_batch", "arguments": {"items": ["README.md"]}}
    result = _worker("codex", repo, False, [job])[0]
    assert result["parts"]["lengths"] == [len("sample\n")]
    changed = dict(job, arguments={"items": ["backend/sample.py"]}, stamp=result["stamp"])
    with patch.object(tool_scope, "read_snapshot", wraps=read_snapshot) as snapshot:
        current = _worker("codex", repo, False, [changed])[0]
        assert "class Item" in str(current["reply"])
        snapshot.assert_called_once()
        assert snapshot.call_args.args[0].name == "sample.py"


@pytest.mark.parametrize("name", ["read_batch", "inspect_code"])
def test_stamp_must_cover_every_explicit_read(repo: Path, name: str) -> None:
    items = ["README.md", "backend/sample.py"]
    arguments: dict[str, Any] = {"items": items}
    if name == "inspect_code":
        arguments.update(path="README.md", query="sample")
    job = {"name": name, "arguments": arguments}
    readme = {"name": "read_batch", "arguments": {"items": [items[0]]}}
    stamp = _worker("codex", repo, False, [readme])[0]["stamp"]
    stamp["manifest"] = tool_cache.manifest_digest(sorted(items))
    (repo / items[1]).write_text("new_value = 2", encoding="utf8")
    current = _worker("codex", repo, False, [dict(job, stamp=stamp)])[0]
    assert "new_value = 2" in str(current["reply"])
    (repo / items[1]).unlink()
    missing = _worker("codex", repo, False, [dict(job, stamp=stamp)])[0]
    assert not missing["reply"]["success"]


def test_equivalent_batch_preserves_requests_and_reply_order(repo: Path) -> None:
    query = {
        "query": ["count", "Item", "count"],
        "path": [r"backend\sample.py", "backend/sample.py"],
    }
    read = {"items": ["README.md", "backend/sample.py:Item"]}
    other = {"query": ["Item", "count"], "path": "backend/sample.py"}
    calls = [
        ("inspect_code", {**query, **read}),
        ("search_files", {"pattern": [r"BACKEND\*.py", "README.md"]}),
        ("inspect_code", {**other, **read}),
        ("search_files", {"pattern": ["readme.md", "README.md", "backend/*.py"]}),
        ("inspect_code", {**other, "items": read["items"][::-1]}),
    ]
    with patch.object(agent_tools, "_sandbox", side_effect=_worker) as sandbox:
        first, files, reordered, folded, swapped = agent_tools.call_read_batch("codex", repo, calls)
        jobs = sandbox.call_args.args[-1]
        assert len(jobs) == 3
        assert jobs[0]["arguments"]["query"] == ["count", "Item", "count"]
        assert jobs[0]["arguments"]["path"] == [r"backend\sample.py", "backend/sample.py"]
        assert first["success"] and first is reordered and first != swapped
        assert files is folded and "backend/sample.py" in str(files) and "README.md" in str(files)


def test_same_term_or_same_path_pairs_collapse_into_one_union_each(repo: Path) -> None:
    paths = ["backend", "README.md"]
    calls: list[tuple[str, object]] = [
        ("search_code", dict(query=["Item", "count"], path=["backend", "./backend"], paired=True)),
        ("search_code", dict(query=["count", "Item"], path="backend")),
        ("search_code", dict(query=["sample", "sample"], path=paths, paired=True)),
        ("search_code", dict(query="sample", path=paths)),
        ("search_code", dict(query=["sample", "Item"], path=paths, paired=True)),
    ]
    expected = [agent_tools._execute(repo, False, name, args) for name, args in calls]
    with (
        tool_cache.tool_session(),
        patch.object(agent_tools, "_sandbox", side_effect=_worker) as run,
    ):
        results = agent_tools.call_read_batch("codex", repo, calls)
        assert results == expected and results[0] is results[1] and results[2] is results[3]
        assert len(run.call_args.args[-1]) == 3 and tool_cache.read_counts() == (2, 5)


def test_scope_pairing_and_word_boundaries_are_part_of_cache_identity(repo: Path) -> None:
    args = dict(query=["Item", "sample"], path=["backend", "README.md"], paired=True)
    calls: list[tuple[str, object]] = [
        ("search_code", args),
        ("search_code", dict(args, query=["sample", "Item"])),
        ("search_code", dict(args, query=["sample", "Item"], paired=False)),
        ("search_code", dict(query="Ite", path="backend")),
        ("search_code", dict(query="Ite", path="backend", whole_word=True)),
    ]
    with patch.object(agent_tools, "_sandbox", side_effect=_worker), tool_cache.tool_session():
        hit, swapped, union, partial, word = agent_tools.call_read_batch("codex", repo, calls)
        assert "class Item" in str(hit) and "README.md" in str(hit)
        assert swapped == word == agent_tools._result()
        assert union == hit and "class Item" in str(partial)
        (repo / "README.md").write_text("other\n", encoding="utf8")
        new = agent_tools.call_tool("codex", repo, False, *calls[0])
        assert "class Item" in str(new) and "README.md" not in str(new)


@pytest.mark.parametrize("name", ["search_code", "inspect_code"])
def test_auto_read_isolated_and_rechecked_when_definition_changes(repo: Path, name: str) -> None:
    args = {"query": "Item", "path": "backend"}
    direct = {**args, "items": ["README.md"]} if name == "inspect_code" else args
    expanded = dict(direct, auto_read=True)
    calls: list[tuple[str, object]] = [(name, direct), (name, expanded), (name, expanded)]
    with patch.object(agent_tools, "_sandbox", side_effect=_worker), tool_cache.tool_session():
        hits, first, reused = agent_tools.call_read_batch("codex", repo, calls)
        assert first is reused and "count = 1" in str(first) and "count =" not in str(hits)
        assert agent_tools.call_tool("codex", repo, False, name, expanded) is first
        (repo / "backend/sample.py").write_text("class Item:\n    count = 2\n", encoding="utf8")
        changed = agent_tools.call_tool("codex", repo, False, name, expanded)
        assert "count = 2" in str(changed)
        (repo / "backend/second.py").write_text("class Item: pass\n", encoding="utf8")
        ambiguous = agent_tools.call_tool("codex", repo, False, name, expanded)
        assert "second.py" in str(ambiguous) and "count =" not in str(ambiguous)


def test_pattern_size_checked_before_casefold_and_union(repo: Path) -> None:
    term = "ß" * 300
    calls: list[tuple[str, object]] = [
        ("search_files", {"pattern": term}),
        ("search_files", {"pattern": [term, term]}),
        ("search_files", {"pattern": [term.casefold()]}),
        ("search_files", {"pattern": [term] * 9}),
        ("search_files", {"pattern": [term, ""]}),
    ]
    with patch.object(agent_tools, "_sandbox", side_effect=_worker):
        first, same, long, many, blank = agent_tools.call_read_batch("codex", repo, calls)
        assert first is same and first["success"]
        for failure in long, many, blank:
            assert "invalid_arguments" in str(failure)


def test_role_change_reuses_only_current_authorized_evidence(repo: Path) -> None:
    def search(role: Role, query: str | list[str]) -> dict[str, object]:
        namespace: dict[str, Any] = agent_tools.tool_specs(False, role)[0]
        allowed = {tool["name"] for tool in namespace["tools"]}
        name, args = agent_tools.resolve_fork_tool(
            "search_code", {"query": query, "path": "backend"}, allowed
        )
        return agent_tools.call_tool("codex", repo, False, name, args)

    with (
        tool_cache.tool_session(),
        patch.object(agent_tools, "_sandbox", side_effect=_worker) as sandbox,
        patch.object(agent_tools, "_execute", wraps=agent_tools._execute) as execute,
    ):
        first = search(Role.PROJECT_MANAGER, ["count", "count"])
        assert "count = 1" in str(first)
        assert search(Role.CODE_REVIEWER, "count") is first
        assert sandbox.call_count == 2 and execute.call_count == 1
        assert "stamp" in sandbox.call_args.args[-1][0]
        (repo / "backend/sample.py").write_text("count = 2\n", encoding="utf8")
        assert "count = 2" in str(search(Role.TEST_ENGINEER, ["count"]))
        assert execute.call_count == 2
        with tool_cache.tool_session():
            assert "count = 2" in str(search(Role.CODE_REVIEWER, "count"))
            assert "stamp" not in sandbox.call_args.args[-1][0]


def test_distinct_validation_and_first_error_are_preserved(repo: Path) -> None:
    symbol = {"symbol": True, "query": "Item"}
    calls: list[tuple[str, object]] = [
        ("search_code", symbol),
        ("search_code", {**symbol, "query": ["Item"]}),
        ("search_code", {**symbol, "path": [""]}),
        ("find_symbol", {"symbol": "Item", "path": "README.md"}),
        ("find_symbol", {"symbol": "Item", "path": ["README.md"]}),
        ("find_symbol", {"symbol": "Item", "path": ["../bad", "uv.lock"]}),
        ("find_symbol", {"symbol": "Item", "path": ["uv.lock", "../bad"]}),
    ]
    (repo / "uv.lock").touch()
    with patch.object(agent_tools, "_sandbox", side_effect=_worker), tool_cache.tool_session():
        found, invalid, empty, file, paths, bad, denied = agent_tools.call_read_batch(
            "codex", repo, calls
        )
        assert found["success"] and "Item" in str(found)
        assert "invalid_arguments" in str(invalid) and "invalid_arguments" in str(empty)
        assert "unsupported_file" in str(file) and paths["success"]
        assert "invalid_path" in str(bad) and "access_denied" in str(denied)
        assert not agent_tools.call_tool("codex", repo, False, *calls[1])["success"]
