"""在真实工具契约和临时 Git 清单上核对截断、续读与角色隔离。"""

import json
import re
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from workbench.tools import agent_tools, source_tools, tool_cache
from workbench.tools.continuation import read_session
from workbench.tools.tool_reply import ToolBody, decode_reply, parse_replies


def _sandbox(
    executable: str, root: Path, verify: bool, jobs: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    assert not verify
    raw = json.dumps(agent_tools._run_jobs(root, verify, jobs), ensure_ascii=False).encode()
    return parse_replies(raw, jobs, cacheable=agent_tools._CACHEABLE)


@pytest.fixture
def repo(tmp_path: Path) -> Iterator[Path]:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "sample.py").write_text(
        "".join(f"value_{i:04d} = {i:04d}.0\n" for i in range(1, 1001)), encoding="utf8"
    )
    with tool_cache.tool_session(), patch.object(agent_tools, "_sandbox", side_effect=_sandbox):
        yield tmp_path


def _read(repo: Path, item: str, **options: object) -> ToolBody:
    name = "inspect_code" if options else "read_batch"
    reply = agent_tools.call_tool("mock", repo, False, name, {"items": [item], **options})
    assert "snapshot" not in str(reply)
    return decode_reply(name, reply)


def test_read_missing_lines_exactly_once_across_pages(repo: Path) -> None:
    with read_session():
        body = _read(repo, "sample.py")
        assert body.gaps and body.gaps[0].reason == "file" and body.next_reads
        ticket = body.next_reads[0]
        seen = re.findall(r"value_(\d+)", body.text)
        assert seen[0] == "0001" and seen[-1] == "1000"
        assert _read(repo, ticket.id + ":1-2").status == "error"
        body = _read(repo, ticket.id + ":500-501")
        assert body.next_reads and len(body.next_reads) == 2
        assert not body.truncated and _read(repo, ticket.id).status == "error"
        seen.extend(re.findall(r"value_(\d+)", body.text))
        remaining = list(body.next_reads)
        while remaining:
            body = _read(repo, remaining.pop().id)
            assert body.status == "ok"
            seen.extend(re.findall(r"value_(\d+)", body.text))
            remaining.extend(body.next_reads or [])
        assert sorted(map(int, seen)) == list(range(1, 1001))
        stats = tool_cache.read_recovery()
        assert stats and stats.opened == stats.closed and stats.estimated_tokens > 0
        assert stats.continuations == stats.continued + 2


def test_cached_truncation_issues_fresh_ticket_and_rejects_stale_snapshot(repo: Path) -> None:
    with read_session():
        first = _read(repo, "sample.py:5-976")
        assert first.next_reads
        old = first.next_reads[0]
    with read_session():
        cached = _read(repo, "sample.py:5-976")
        assert cached.next_reads and old.id != cached.next_reads[0].id
        assert _read(repo, old.id).status == "error"
        (repo / "sample.py").write_text("unexpected = 1\n", encoding="utf8")
        failed = _read(repo, cached.next_reads[0].id)
        assert failed.status == "error" and "unexpected" not in failed.text


def test_inspect_only_issues_file_ticket_and_sandbox_cannot_choose_the_path(repo: Path) -> None:
    with read_session():
        body = _read(repo, "sample.py:1-1000", query="value_", path="sample.py")
        assert body.gaps and {g.reason for g in body.gaps} == {"search", "file"}
        assert body.next_reads and [r.section for r in body.next_reads] == [2]
        after = _read(repo, body.next_reads[0].id)
        assert after.status == "ok" and "value_" in after.text
    jobs = [{"name": "read_batch", "arguments": {"items": ["sample.py"]}}]
    results = agent_tools._run_jobs(repo, False, jobs)
    page = results[0]["pages"][0]
    for invalid in ({"path": "outside.py"}, {"section": 2}, {"missing_end": 50000}):
        results[0]["pages"] = [{**page, **invalid}]
        with pytest.raises(ValueError, match="工具回执无效"):
            parse_replies(json.dumps(results).encode(), jobs, cacheable=agent_tools._CACHEABLE)


def test_single_line_must_fit_with_its_real_line_number(repo: Path) -> None:
    (repo / "sample.py").write_text("a = 1\n" + "#" * 7992 + "\nb = 2\n", encoding="utf8")
    with read_session():
        body = _read(repo, "sample.py")
        assert body.gaps and body.gaps[0].reason == "line"
        assert body.gaps[0].missing_start == body.gaps[0].missing_end == 2
        assert not body.next_reads


@pytest.mark.parametrize("size", [7970, 7990])
def test_long_rows_either_make_progress_or_report_failure(repo: Path, size: int) -> None:
    (repo / "sample.py").write_text("x" * size + "\n" + "y" * size + "\n", encoding="utf8")
    with read_session():
        body = _read(repo, "sample.py")
        assert body.next_reads
        rest = _read(repo, body.next_reads[0].id)
        stats = tool_cache.read_recovery()
        assert stats and stats.continuations == 1
        if size == 7970:
            assert "x" * size in body.text and "y" * size in rest.text
            assert stats.continued == stats.closed == 1
        else:
            assert rest.status == "error" and not rest.next_reads
            assert stats.continued == stats.closed == 0
            assert "y" * size in _read(repo, "sample.py:2-2").text


def test_long_first_row_preserves_complete_notice_within_budget(repo: Path) -> None:
    (repo / "sample.py").write_text("x" * 7970 + "\n" + "y" * 9000 + "\n", encoding="utf8")
    raw = source_tools.read_batch(repo, ["sample.py"])
    assert len(raw) <= 8000 and raw.endswith("… 省略 L2-2")
    with read_session():
        body = _read(repo, "sample.py")
        assert body.text == raw and body.gaps and body.gaps[0].reason == "line"
        assert not body.next_reads


@pytest.mark.parametrize("partial", [True, False])
def test_unreadable_line_stays_unresolved_without_issuing_a_dead_ticket(
    repo: Path, partial: bool
) -> None:
    text = "header\n" + "x" * 9000 + "\n" + "item\n" * 1500 + "last\n\n"
    (repo / "sample.py").write_text(text, encoding="utf8")
    with read_session():
        body = _read(repo, "sample.py")
        assert body.next_reads
        ticket = body.next_reads[0]
        seen = body.text.count("item")
        if partial:
            body = _read(repo, ticket.id + ":2-4")
            assert body.gaps and body.gaps[0].reason == "line"
            assert body.next_reads and body.next_reads[0].start == 5
            seen += body.text.count("item")
        while body.next_reads:
            assert len(body.next_reads) == 1
            ticket = body.next_reads[0]
            assert (ticket.start, ticket.end) != (2, 2)
            body = _read(repo, ticket.id)
            assert body.status == "ok"
            seen += body.text.count("item")
        stats = tool_cache.read_recovery()
        assert stats and stats.line == 1 and stats.opened - stats.closed == 1
        assert seen == 1500


def test_targeting_only_an_oversized_line_explains_how_to_recover(repo: Path) -> None:
    text = "header\n" + "x" * 9000 + "\n" + "item\n" * 1500
    (repo / "sample.py").write_text(text, encoding="utf8")
    with read_session():
        body = _read(repo, "sample.py")
        assert body.next_reads
        ticket = body.next_reads[0]
        failed = _read(repo, ticket.id + ":2-2")
        assert failed.error == "output_limit" and "按原路径" in failed.text
        assert not failed.next_reads and _read(repo, ticket.id).status == "error"
        assert "3: item" in _read(repo, "sample.py:3-4").text
