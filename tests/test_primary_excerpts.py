"""独占定位多主定义必须一起送达，不能按首个成功的定义放行。"""

from pathlib import Path
from unittest.mock import patch

import pytest

from workbench.agents import Role
from workbench.context import role_evidence
from workbench.context.source_context import build_source_context
from workbench.retrieval.code_index import Symbol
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


@pytest.mark.parametrize("role", list(Role))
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
