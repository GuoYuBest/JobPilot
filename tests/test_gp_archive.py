"""GP 只读回填与后续判分共用代码评测归档。"""

import json
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import pytest

from workbench.evaluation import gp_archive, gp_eval
from workbench.evaluation.gp_case import GP_LIMIT_TASK as TASK
from workbench.monitor.backend.swe_api import REPORT_NAME, read_swe_history

_IDENTITY = dict(
    base="a" * 40, documents="b" * 40, prompt="c" * 64, reference="d" * 64, hidden="e" * 64
)
_NAME = "gp-002-archive"


def _save(path: Path, value: object) -> None:
    path.write_text(json.dumps(value), encoding="utf8")


def _answer(folder: Path, direct: bool = False, **extra: object) -> None:
    side = "direct" if direct else "gemma"
    dest = folder / side
    dest.mkdir(exist_ok=True)
    (dest / "candidate.patch").write_bytes(b"not executable")
    _save(dest / "checks.json", {"old": True, "new": True})
    data = dict(
        task_id=TASK.id,
        side=side,
        status="resolved",
        model="remote" if direct else "gemma4:12b",
        elapsed_ms=103,
        input_tokens=72,
        output_tokens=12,
        reason="private",
        secret="private",
        request_id=None if direct else "1" * 32,
        patch_sha256=sha256(b"not executable").hexdigest(),
        stages=[
            dict(
                role="direct" if direct else "backend_developer",
                phase="direct" if direct else "task",
                tools=1,
                responses=2,
                elapsed_ms=102.7,
                input_tokens=72,
                output_tokens=12,
                cached_input_tokens=None,
            )
        ],
    )
    _save(dest / "receipt.json", {**data, **extra})


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / _NAME
    path.mkdir()
    _save(path / "baseline.json", {"old": True, "new": False})
    _save(
        path / "manifest.json",
        dict(_IDENTITY, baseline=sha256((path / "baseline.json").read_bytes()).hexdigest()),
    )
    _answer(path)
    monkeypatch.setattr(gp_archive, "read_gp_actions", lambda *_: None)
    return path


def test_current_and_archive_cli_add_only_missing_arm(folder: Path, tmp_path: Path) -> None:
    directory = tmp_path / "history"
    directory.mkdir()
    with (
        patch.object(gp_eval, "_OUTPUT", tmp_path),
        patch.object(gp_eval, "_identity", return_value=_IDENTITY),
        patch.object(gp_eval, "base_commit", return_value=_IDENTITY["base"]),
        patch.object(gp_eval, "get_llm_log_directory", return_value=directory),
        patch.object(gp_eval, "run_development", side_effect=AssertionError),
        patch.object(gp_eval, "gp_checks", side_effect=AssertionError),
    ):
        for action in ("report", "archive", "archive"):
            with patch("sys.argv", ["gp_eval", action, _NAME]):
                gp_eval.main()
            _answer(folder, direct=True)
    history = read_swe_history(directory)
    assert history.skipped == 0 and len(history.reports) == 1
    report = history.reports[0]
    assert report.id == "swe-" + _NAME and "private" not in report.model_dump_json()
    assert (folder / "report.md").exists() and not (directory / REPORT_NAME).exists()
    row = report.cases[0]
    assert row.direct and row.direct.gp and row.direct.gp.model == "remote"
    assert row.platform and row.platform.gp and row.platform.gp.model == "gemma4:12b"
    assert row.platform.fixed == row.platform.retained == 1
    assert row.platform.gp.phases[0].cached_input_tokens is None
    _answer(folder, model="changed")
    with pytest.raises(ValueError, match="不同结果"):
        gp_archive.archive_gp(folder, directory, TASK, _IDENTITY)
    assert read_swe_history(directory) == history


def test_recovered_actions_can_be_added_but_not_replaced(folder: Path, tmp_path: Path) -> None:
    directory = tmp_path / "history"
    gp_archive.archive_gp(folder, directory, TASK, _IDENTITY)
    _answer(folder, direct=True)
    action = dict(name="git_diff", calls=1, failed=0, elapsed_ms=2)
    with patch.object(gp_archive, "read_gp_actions", return_value=[action]):
        report = gp_archive.archive_gp(folder, directory, TASK, _IDENTITY)
    row = report.cases[0]
    assert row.direct and row.platform and row.platform.gp and row.platform.gp.actions
    assert gp_archive.archive_gp(folder, directory, TASK, _IDENTITY) == report
    with (
        patch.object(gp_archive, "read_gp_actions", return_value=[{**action, "failed": 1}]),
        pytest.raises(ValueError, match="不同结果"),
    ):
        gp_archive.archive_gp(folder, directory, TASK, _IDENTITY)
    assert read_swe_history(directory).reports == [report]


def test_unjudged_and_pending_are_not_promoted(folder: Path, tmp_path: Path) -> None:
    _answer(folder, status="error", assist_padding=True)
    (folder / "gemma/checks.json").unlink()
    _answer(folder, direct=True, status="pending")
    (folder / "direct/checks.json").unlink()
    report = gp_archive.archive_gp(folder, tmp_path / "history", TASK, _IDENTITY)
    row = report.cases[0]
    assert row.direct is None and row.platform and row.platform.status == "error"
    assert row.platform.gp and row.platform.gp.assisted
    assert row.platform.fixed is row.platform.retained is None


@pytest.mark.parametrize(
    "fault",
    ["baseline", "manifest", "checks", "mismatch", "patch", "side", "role", "actions", "empty"],
)
def test_unverified_input_never_published(
    folder: Path, tmp_path: Path, fault: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "history"
    if fault in ("baseline", "manifest"):
        _save(folder / (fault + ".json"), {})
    elif fault == "checks":
        (folder / "gemma/checks.json").unlink()
    elif fault == "mismatch":
        _save(folder / "gemma/checks.json", {"old": True, "new": False})
    elif fault == "patch":
        (folder / "gemma/candidate.patch").write_text("changed")
    elif fault == "side":
        _answer(folder, side="direct")
    elif fault == "role":
        _answer(
            folder, stages=[dict(role="direct", phase="direct", input_tokens=72, output_tokens=12)]
        )
    elif fault == "actions":
        monkeypatch.setattr(
            gp_archive,
            "read_gp_actions",
            lambda *_: [dict(name="git_diff", calls=2, failed=1, elapsed_ms=2)],
        )
    else:
        _answer(folder, status="pending")
    with pytest.raises(ValueError):
        gp_archive.archive_gp(folder, directory, TASK, _IDENTITY, historical=True)
    assert not directory.exists()
