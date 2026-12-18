"""等价检索只复用已复核的结果，不改变原始工具请求或错误语义。"""

import os
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from workbench.agents import Role
from workbench.retrieval.code_index import parse_symbols
from workbench.tools import agent_tools, source_tools, tool_cache, tool_scope
from workbench.tools.file_snapshot import read_snapshot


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
    return agent_tools._run_jobs(root, verify, jobs)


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
