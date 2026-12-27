"""独占定位多主定义必须一起送达，不能按首个成功的定义放行。"""

from pathlib import Path
from unittest.mock import patch

import pytest

from workbench.agents import ROUTABLE_ROLES, Role
from workbench.context import role_evidence
from workbench.context.source_context import build_source_context, render_role_evidence
from workbench.retrieval.code_index import Symbol, parse_symbols
from workbench.tools.evidence_scope import use_evidence
from workbench.tools.retrieval_scope import SourceEvidence


def _definition(path: str, name: str, start: int) -> Symbol:
    code = f"def {name}():\n" + "    collect()\n" * 100 + "    return result"
    return Symbol(f"{path}:{name}", start, start + 101, code, "")


_PRIMARY = (
    _definition("workbench/invoice.py", "load", 1),
    _definition("workbench/archive.py", "save", 3),
    _definition("workbench/archive.py", "trim", 108),
)
_HIDDEN = Symbol("workbench/invoice.py:extra", 120, 120, 'def extra(): return "private"', "")


@pytest.mark.parametrize("target", [0, 1])
def test_backend_follows_bound_alias_to_either_primary(target: int) -> None:
    save = Symbol("workbench/bill.py:save", 1, 1, "def save(): pass", "")
    load = Symbol("workbench/books.py:load", 1, 1, "def load(): pass", "")
    name = (save, load)[target].name
    caller = Symbol(
        "workbench/main.py:submit",
        1,
        68,
        "def submit():\n" + "    prepare()\n" * 65 + "    if ready:\n        return lookup()",
        "",
        call_lines=((name, 68),),
    )
    case = Symbol(
        "tests/test_book.py:test_load",
        1,
        115,
        "def test_load():\n    assert before.valid\n    assert private == 'PROTECTED'\n"
        + "    prepare()\n" * 55
        + "    current = lookup()\n"
        + "    cleanup()\n" * 55
        + "    assert current.valid",
        "",
        call_lines=((name, 59),),
    )
    evidence = SourceEvidence(excerpts=(save, load, caller, case))
    coverage: list[tuple[str, int, int, str]] = []
    text = render_role_evidence(
        evidence,
        "task",
        Role.BACKEND_DEVELOPER,
        hints={},
        rows={},
        primary_count=2,
        limit=800,
        coverage=coverage,
    )
    assert len(text) <= 800 and "PROTECTED" not in text and "private" not in text
    assert [entry[-1] for entry in coverage] == ["full", "full", "partial", "partial"]
    assert "def save()" in text and "def load()" in text
    assert "67:     if ready:\n68:         return lookup()" in text
    assert "2:     assert before.valid" in text and "59:     current = lookup()" in text
    assert "115:     assert current.valid" in text and "代码3,4未完整展示" in text
    changed = render_role_evidence(
        evidence,
        "repair",
        Role.BACKEND_DEVELOPER,
        hints={case.name: (90, "")},
        rows={},
        primary_count=2,
        limit=800,
    )
    assert "90:     cleanup()" in changed and "PROTECTED" not in changed


def test_spare_room_completes_fields_without_hiding_other_primary_or_gaps() -> None:
    path = "workbench/book.py"
    code = (
        "class Ledger:\n"
        + "".join(f"    entry_{n}: int = 0\n" for n in range(16))
        + "    net: int\n    def compute(self):\n        return self.net\n\ndef save(): pass"
    )

    def render(source: str, limit: int) -> str:
        symbols = parse_symbols(path, source)
        evidence = SourceEvidence(excerpts=(symbols[path + ":Ledger"], symbols[path + ":save"]))
        return render_role_evidence(
            evidence,
            "task",
            Role.BACKEND_DEVELOPER,
            hints={},
            rows={},
            primary_count=2,
            limit=limit,
        )

    text = render(code, 720)
    assert len(text) <= 720 and "18:     net: int\n… 省略 L19-20" in text
    assert "代码1未完整展示" in text and "22: def save()" in text
    assert "net: int" not in render(code, 540)
    masked = render(code.replace("entry_1: int = 0", "entry_1: str = 'PRIVATE'"), 720)
    assert "PRIVATE" not in masked and "net: int" not in masked and "def save()" in masked


@pytest.mark.parametrize("role", ROUTABLE_ROLES)
@pytest.mark.parametrize("limit", [600, 3000])
def test_each_primary_has_numbered_source(tmp_path: Path, role: Role, limit: int) -> None:
    source = SourceEvidence(excerpts=(*_PRIMARY, _HIDDEN))
    coverage: list[tuple[str, int, int, str]] = []
    with (
        use_evidence(tmp_path, "task", "task") as scope,
        patch.object(role_evidence, "role_sources", return_value=source),
    ):
        scope.primary = tuple(s.name for s in _PRIMARY)
        text = build_source_context(tmp_path, "task", role=role, limit=limit, coverage=coverage)
        assert 0 < len(text) <= min(1800, limit)
        for line in ("1: def load():", "3: def save():", "108: def trim():"):
            assert line in text
        assert "private" not in text
        assert [entry[-1] for entry in coverage] == ["partial"] * 3 + ["coordinate"]
        assert scope.known == {s.name for s in source.excerpts}


@pytest.mark.parametrize("missing", [True, False])
def test_unavailable_primary_rejects_entire_selection(tmp_path: Path, missing: bool) -> None:
    source = SourceEvidence(excerpts=_PRIMARY if missing else (*_PRIMARY, _HIDDEN))
    coverage: list[tuple[str, int, int, str]] = []
    with (
        use_evidence(tmp_path, "task", "task") as scope,
        patch.object(role_evidence, "role_sources", return_value=source),
    ):
        scope.primary = tuple(s.name for s in (*_PRIMARY, _HIDDEN))
        scope.known = frozenset(scope.primary)
        assert not build_source_context(
            tmp_path, "test", role=Role.TEST_ENGINEER, coverage=coverage
        )
        assert not scope.known and not coverage
