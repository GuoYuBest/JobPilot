"""冻结题面在独占定位中的文件边界和跨角色快照。"""

from pathlib import Path
from unittest.mock import Mock

import pytest

from workbench.agents import LEGACY_ROLES, Role
from workbench.context import code_map, role_evidence
from workbench.context.context_compression import ContextCompressionError
from workbench.context.source_context import build_source_context
from workbench.evaluation.swe_dataset import TASKS
from workbench.retrieval.project_ranking import retrieval_session
from workbench.tools.evidence_gate import ReadGate
from workbench.tools.evidence_scope import use_evidence
from workbench.tools.retrieval_scope import runtime_task_scope

_API = "workbench/monitor/backend/quiz_api.py"
_MODELS, _STORE = TASKS[2].production_paths
_NEW = TASKS[1].production_paths[0]
_PM = Role.PROJECT_MANAGER
_DEV = Role.BACKEND_DEVELOPER


@pytest.fixture
def sources(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    files = {
        _API: "def parse_json(text): return text\ndef preview(): pass\n",
        _MODELS: "class Run: pass\nclass _Record: pass\ndef _trim_runs(): pass\n",
        _STORE: (
            "def _runs(): return []\ndef _trim_runs(): pass\n"
            "def _store(): pass\nclass RunHistory: pass\ndef read_runs(): pass\n"
        ),
    }
    monkeypatch.setattr(role_evidence, "_guard_selection", lambda _: None)
    monkeypatch.setattr(role_evidence, "load_sources", lambda *a, **kw: files.copy())
    monkeypatch.setattr(role_evidence, "rank_file_candidates", lambda _, items: items)
    monkeypatch.setattr(
        code_map, "select_role_evidence", Mock(return_value={r: () for r in LEGACY_ROLES})
    )
    return files


@pytest.mark.parametrize(
    ("number", "answers", "expected"),
    [
        (2, [[1]], (_API + ":parse_json",)),
        (3, [[1], [2, 1]], (_MODELS + ":Run", _STORE + ":_trim_runs", _STORE + ":_runs")),
        (4, [[2]], (_MODELS + ":_Record",)),
        (5, [[3, 4, 5]], (_STORE + ":_store", _STORE + ":RunHistory", _STORE + ":read_runs")),
    ],
)
def test_frozen_targets_per_file(
    tmp_path: Path,
    sources: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    number: int,
    answers: list[list[int]],
    expected: tuple[str, ...],
) -> None:
    task = TASKS[number - 1]
    features = Mock(return_value=())
    monkeypatch.setattr(role_evidence, "extract_features", features)
    pick = Mock(side_effect=answers)
    monkeypatch.setattr(role_evidence, "select_candidates", pick)
    with (
        use_evidence(
            tmp_path,
            task.prompt,
            task.change_request,
            force_gemma=True,
            production_paths=task.production_paths,
            reference_path=_API if number == 2 else None,
        ) as scope,
        runtime_task_scope(tmp_path, task.prompt, task.change_request),
        retrieval_session(task.prompt, "gemma_code"),
    ):
        text = build_source_context(tmp_path, "document", role=_PM)
        assert scope.primary == expected
        assert all(key in text for key in expected)
        if number == 2:
            target = tmp_path / _NEW
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("def added(): pass", encoding="utf-8")
            assert _NEW not in text
        path = expected[-1].partition(":")[0]
        sources[path] = (
            sources[path]
            .replace("pass", "return 1")
            .replace("return []", "return [1]")
            .replace("return text", "return 1")
        )
        assert "return " in build_source_context(tmp_path, "task", role=_DEV)
        assert pick.call_count == len(answers)
        features.assert_called_once_with(task.change_request, for_code=True)
        if number == 2:
            with monkeypatch.context() as patch:
                patch.setattr(ReadGate, "_changed", {_NEW})
                gate = ReadGate(scope, Role.TEST_ENGINEER, frozenset())
                assert gate.first_denial([_NEW]) is None
                assert gate.first_denial([_STORE]) == "unlisted_path"


@pytest.mark.parametrize("second", [[], [1], [1, 1], [1, 9], [1, True], [2, 3]])
def test_incomplete_second_file_never_grants_partial_access(
    tmp_path: Path, sources: dict[str, str], monkeypatch: pytest.MonkeyPatch, second: list[int]
) -> None:
    task = TASKS[2]
    pick = Mock(side_effect=[[1], second])
    monkeypatch.setattr(role_evidence, "select_candidates", pick)
    with (
        use_evidence(
            tmp_path, task.prompt, task.change_request, production_paths=task.production_paths
        ) as scope,
        runtime_task_scope(tmp_path, task.prompt, task.change_request),
        retrieval_session(task.prompt, "gemma_code"),
    ):
        with pytest.raises(ContextCompressionError):
            build_source_context(tmp_path, "document", role=_PM)
        assert pick.call_count == 2
        assert not (scope.primary or scope.known or scope.choices)


@pytest.mark.parametrize("problem", ["exists", "missing", "extra", "appeared"])
def test_new_target_cannot_impersonate_existing_file(
    tmp_path: Path, sources: dict[str, str], monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    task = TASKS[1]
    target = tmp_path / _NEW
    target.parent.mkdir(parents=True, exist_ok=True)
    paths = task.production_paths
    if problem == "exists":
        target.touch()
    elif problem == "missing":
        del sources[_API]
    elif problem == "extra":
        paths += (_MODELS,)

    def pick(*args: object, **kwargs: object) -> list[int]:
        target.touch()
        return [1]

    monkeypatch.setattr(role_evidence, "select_candidates", pick)
    with (
        use_evidence(
            tmp_path, task.prompt, task.change_request, production_paths=paths, reference_path=_API
        ) as scope,
        runtime_task_scope(tmp_path, task.prompt, task.change_request),
        retrieval_session(task.prompt, "gemma_code"),
    ):
        with pytest.raises(ContextCompressionError):
            build_source_context(tmp_path, "document", role=_PM)
        assert not (scope.primary or scope.known or scope.choices)
        assert scope.attempted == (problem == "appeared")
