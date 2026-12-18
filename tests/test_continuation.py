"""续读只在当前角色和工作区内有效，不扩大原读取范围。"""

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import ValidationError

from workbench.tools import continuation
from workbench.tools.continuation import Continuations, Pending, Ticket, current_reads, read_session
from workbench.tools.tool_scope import ToolError

_ITEM = "backend/example.py:Example.run@12"
_SNAPSHOT = "c" * 64


def _register(reads: Continuations, root: Path) -> Ticket:
    ticket = reads.register(root, _ITEM, _SNAPSHOT, 40, 80)
    assert ticket is not None
    return ticket


def test_session_isolation_and_late_completions(tmp_path: Path) -> None:
    assert current_reads() is None
    with read_session() as reads:
        first = _register(reads, tmp_path)
        assert _ITEM not in first.model_dump_json() and _SNAPSHOT not in first.model_dump_json()
        assert current_reads() is reads
        with read_session() as other:
            assert current_reads() is other
            with pytest.raises(ToolError):
                other.reserve(tmp_path, first.id)
        assert current_reads() is reads
        with pytest.raises(ToolError):
            reads.reserve(tmp_path / "other", first.id)
        work = reads.reserve(tmp_path, first.id)
        assert (work.item, work.snapshot, work.start, work.end) == (_ITEM, _SNAPSHOT, 40, 80)
        assert _ITEM not in repr(work)
        stale = _register(reads, tmp_path)
        copied = copy_context()
    assert current_reads() is None
    assert copied.run(current_reads) is reads
    assert reads.finish(work, success=True, missing=(42, 79)) == []
    with pytest.raises(ToolError):
        reads.reserve(tmp_path, stale.id)
    assert reads.register(tmp_path, _ITEM, _SNAPSHOT, 40, 80) is None


@pytest.mark.parametrize(
    ("missing", "remaining"),
    [
        (None, [(40, 49), (71, 80)]),
        ((50, 55), [(40, 55), (71, 80)]),
        ((65, 70), [(40, 49), (65, 80)]),
        ((55, 65), [(40, 49), (55, 65), (71, 80)]),
        ((50, 70), []),
    ],
)
def test_precise_read_subtracts_only_returned_lines(
    tmp_path: Path, missing: tuple[int, int] | None, remaining: list[tuple[int, int]]
) -> None:
    with read_session() as reads:
        ticket = _register(reads, tmp_path)
        partial = reads.reserve(tmp_path, ticket.id + ":50-70")
        assert reads.finish(replace(partial), success=True) == []
        tickets = reads.finish(partial, success=True, missing=missing, returned_chars=90)
        assert [(t.start, t.end) for t in tickets] == remaining
        assert reads.finish(partial, success=True) == []
        with pytest.raises(ToolError):
            reads.reserve(tmp_path, ticket.id)
        for fragment in tickets:
            next_part = reads.reserve(tmp_path, fragment.id)
            assert (next_part.start, next_part.end) == (fragment.start, fragment.end)
            assert reads.finish(next_part, success=True) == []


def test_invalid_input_does_not_consume_a_valid_ticket(tmp_path: Path) -> None:
    with read_session() as reads:
        ticket = _register(reads, tmp_path)
        for suffix in (":40-39", ":0-80", ":39-40", ":80-81", ":50", ":４０-80", ":40-80\n"):
            with pytest.raises(ToolError) as exc:
                reads.reserve(tmp_path, ticket.id + suffix)
            assert exc.value.code == "invalid_arguments" and _ITEM not in exc.value.detail
        pending = reads.reserve(tmp_path, ticket.id + ":40-40")
        with pytest.raises(ValueError, match="越界"):
            reads.finish(pending, success=True, missing=(40, 41))
        assert reads.finish(pending, success=True) == []
        with pytest.raises(ValidationError):
            Ticket(id=ticket.id, start=True, end=2)
        with pytest.raises(ValidationError):
            Ticket(id=ticket.id, start=8, end=7)
        with pytest.raises(ValueError):
            reads.register(tmp_path, _ITEM, "bad", 1, 4)


def test_concurrent_reservation_and_failed_reply(tmp_path: Path) -> None:
    with read_session() as reads:
        ticket = _register(reads, tmp_path)

        def reserve(_: int) -> Pending | None:
            try:
                return reads.reserve(tmp_path, ticket.id + ":41-79")
            except ToolError:
                return None

        with ThreadPoolExecutor(max_workers=4) as executor:
            accepted = [result for result in executor.map(reserve, range(16)) if result]
        assert len(accepted) == 1
        assert reads.finish(accepted[0], success=False) == []
        with pytest.raises(ToolError):
            reads.reserve(tmp_path, ticket.id)


def test_limits_shared_by_siblings_and_released_on_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(continuation, "_MAX_OPEN", 2)
    monkeypatch.setattr(continuation, "_MAX_PAGES", 2)
    monkeypatch.setattr(continuation, "_MAX_REQUESTS", 3)
    with read_session() as reads:
        ticket = _register(reads, tmp_path)
        pending = reads.reserve(tmp_path, ticket.id + ":50-60")
        left, right = reads.finish(pending, success=True)
        assert reads.register(tmp_path, _ITEM, _SNAPSHOT, 1, 2) is None
        work = reads.reserve(tmp_path, right.id)
        assert reads.finish(work, success=True, missing=(70, 80)) == []
        with pytest.raises(ToolError, match="invalid_arguments"):
            reads.reserve(tmp_path, left.id)
        next_ticket = _register(reads, tmp_path)
        third = reads.reserve(tmp_path, next_ticket.id)
        assert reads.finish(third, success=True, missing=(70, 80)) == []
        assert reads.register(tmp_path, _ITEM, _SNAPSHOT, 1, 2) is None
    with read_session() as fresh:
        item = fresh.reserve(tmp_path, _register(fresh, tmp_path).id)
        monkeypatch.setattr(continuation, "_MAX_CHARS", 30)
        assert fresh.finish(item, success=True, missing=(42, 80), returned_chars=30) == []
