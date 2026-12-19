"""首包源码与后续请求的统计边界，使用模拟回执。"""

from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from backend.config import DevelopmentSettings
from workbench.agents import Role
from workbench.evaluation import swe_trial, trial_metrics
from workbench.evaluation.swe_dataset import TASKS
from workbench.tools.agent_tools import _result
from workbench.tools.read_metrics import current_read_requests, measure_read_requests

_ROLE = Role.CODE_REVIEWER
_PATH = "workbench/tools/invoice.py"
_KEY = f"{_PATH}:Invoice"


def test_request_items_relative_to_each_call_without_saving_content(tmp_path: Path) -> None:
    with measure_read_requests(track_coverage=True) as sample:
        sample.start_context(_ROLE, [(_KEY, 1, 9, "partial"), (_KEY + ".save", 5, 7, "full")])
        sample.record(
            tmp_path,
            _ROLE,
            [
                ("read_batch", {"items": [_PATH, _KEY, _PATH + ":4-6", _PATH + ":8-10"]}),
                ("inspect_code", {"items": [_PATH + ":1-2", _KEY + ".save", "README.md"]}),
                ("search_code", {"query": "private"}),
                ("read_batch", {"items": [_KEY + ".save"]}),
                ("read_batch", {"items": [_KEY + ".save"]}),
                ("read_batch", {"items": ["@more-private", None, _PATH + ":save"]}),
            ],
            [
                _result("sample"),
                _result("sample"),
                _result("sample"),
                _result("sample", "access_denied"),
                _result(""),
                _result("sample"),
            ],
        )
        sample.start_context(_ROLE, [(_KEY, 1, 2, "coordinate")])
        sample.record(tmp_path, _ROLE, [("read_batch", {"items": [_KEY]})], [_result("sample")])
        sample.start_context(_ROLE, [])
        sample.record(tmp_path, _ROLE, [("read_batch", {"items": [_KEY]})], [_result("sample")])
        coverage = sample.coverage()[_ROLE]
        assert coverage.initial == {"partial": 1, "full": 1, "coordinate": 1}
        assert coverage.requests == {
            "partial": 2,
            "full": 1,
            "overlap": 3,
            "outside": 1,
            "unknown": 5,
            "coordinate": 1,
        }
        assert sum(sample.snapshot()[_ROLE].selectors.values()) == 14
        assert not any(s in coverage.model_dump_json() for s in ("sample", "invoice", "private"))


def test_ambiguous_symbol_and_truncated_range_keep_request_semantics(tmp_path: Path) -> None:
    with measure_read_requests(track_coverage=True) as sample:
        sample.start_context(_ROLE, [(_KEY, 1, 2, "full"), (_KEY, 5, 9, "partial")])
        sample.record(
            tmp_path,
            _ROLE,
            [("read_batch", {"items": [_KEY, _PATH + ":5-9", _PATH + ":10-12"]})],
            [_result("[2 truncated]\n5: example", name="read_batch")],
        )
        assert sample.coverage()[_ROLE].requests == {"unknown": 1, "partial": 1, "outside": 1}
        assert sample.snapshot()[_ROLE].truncated == 1


@pytest.mark.parametrize("runtime,exclusive", [(False, False), (True, False), (True, True)])
def test_archive_includes_roles_without_reads_only_for_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runtime: bool, exclusive: bool
) -> None:
    settings = DevelopmentSettings(standard_tools=True, project_retrieval="gemma_code")
    monkeypatch.setattr(swe_trial, "get_development_settings", lambda: settings)
    monkeypatch.setattr(trial_metrics, "get_development_settings", lambda: settings)
    monkeypatch.setattr(swe_trial, "base_commit", lambda _: "base")
    monkeypatch.setattr(swe_trial, "prepare", lambda *_: None)
    monkeypatch.setattr(swe_trial, "get_development_task", lambda _: None)
    monkeypatch.setattr(swe_trial, "_tokens", lambda *_: (0, 0))

    def run(prompt: str, *, execute: bool) -> SimpleNamespace:
        sample = current_read_requests()
        assert sample and sample.track_coverage is runtime
        sample.start_context(_ROLE, [(_KEY, 1, 2, "full")])
        sample.start_context(Role.TEST_ENGINEER, [(_KEY, 1, 2, "partial")])
        sample.record(
            tmp_path, Role.TEST_ENGINEER, [("read_batch", {"items": [_KEY]})], [_result("sample")]
        )
        return SimpleNamespace(request_id="rid", intent="execution", roles=[], status="blocked")

    monkeypatch.setattr(swe_trial, "run_development", run)
    swe_trial.attempt(
        TASKS[0],
        "base",
        "gpt-test",
        "platform",
        tmp_path / "JP-001-platform",
        runtime_policy=runtime,
        gemma_only=exclusive,
    )
    archive = trial_metrics.TrialMetrics.load(tmp_path, "JP-001", "rid")
    assert archive and archive.read_requests and _ROLE not in archive.read_requests
    if not runtime:
        assert "source_coverage" not in archive.model_dump()
        return
    assert archive.source_coverage
    assert archive.source_coverage[_ROLE].requests == {}
    assert archive.source_coverage[Role.TEST_ENGINEER].requests == {"partial": 1}
    raw = archive.model_dump_json()
    for old, new in (
        ('"requests":{}', '"requests":{"full":1}'),
        ('"initial":{"full":1}', '"initial":{"private":1}'),
        ('"initial":{"full":1}', '"initial":{"full":true}'),
        ('"requests":{"partial":1}', '"requests":{"coordinate":1}'),
        ('"policy":"runtime"', '"policy":"fixed"'),
    ):
        assert old in raw
        with pytest.raises(ValidationError):
            trial_metrics.TrialMetrics.model_validate_json(raw.replace(old, new))
