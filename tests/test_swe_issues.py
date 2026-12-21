"""从 SWE 命令到隔离复盘库。全程使用临时归档、虚构事件和模拟作答。"""

import hashlib
import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from test_capture_feedback import completed_state as completed_state

from workbench.evaluation import issue_store, swe_eval, swe_issues, swe_trial
from workbench.evaluation.swe_archive import load_sample
from workbench.evaluation.swe_dataset import TASKS
from workbench.evaluation.swe_trial import TrialReceipt
from workbench.evaluation.trial_metrics import TrialMetrics
from workbench.workflow.chat_request import ChatRequest
from workbench.workflow.intent.task_state import TaskState
from workbench.workflow.task_store import DevelopmentTask

_TASK = TASKS[0]
_RID = "a" * 32
_BUILD = "b" * 16
_PATCH = b"example only"


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, completed_state: TaskState) -> Path:
    root = tmp_path / "swe-issues"
    root.mkdir()
    logs = tmp_path / "logs"
    logs.mkdir()
    monkeypatch.setattr(issue_store, "issue_path", lambda: tmp_path / "isolated" / "issues.sqlite3")
    monkeypatch.setattr(swe_eval, "_OUTPUT", tmp_path)
    monkeypatch.setattr(swe_issues, "OUTPUT", tmp_path)
    monkeypatch.setattr(swe_eval, "TASKS", (_TASK,))
    monkeypatch.setattr(swe_eval, "base_commit", lambda _: "d" * 40)
    monkeypatch.setattr(swe_eval, "get_llm_log_directory", lambda *_: logs)
    monkeypatch.setattr(swe_issues, "get_llm_log_directory", lambda *_: logs)
    with patch.object(
        swe_eval, "checks", side_effect=[{"fix": False, "keep": True}, {"fix": True, "keep": True}]
    ):
        swe_eval.calibrate(root, "gpt-test")
    snapshot = DevelopmentTask(
        request_id=_RID,
        is_evaluation=True,
        request=ChatRequest(text=_TASK.prompt),
        state=completed_state,
    )
    monkeypatch.setattr(swe_issues, "read_task_snapshot", lambda rid: snapshot)
    items: list[dict[str, object]] = [
        dict(event="request.started", build_id=_BUILD),
        dict(event="material.reread", after_tokens=21),
        dict(event="request.finished", status="routed"),
    ]
    (logs / "llm.jsonl").write_text(
        "".join(
            json.dumps(dict(request_id=_RID, level="INFO", timestamp="2026-12-20T03:00:00Z", **e))
            + "\n"
            for e in items
        ),
        encoding="utf8",
    )
    return root


def _write(folder: Path) -> TrialReceipt:
    dest = folder / f"{_TASK.id}-platform"
    dest.mkdir()
    receipt = TrialReceipt(
        status="error",
        reason="waiting",
        request_id=_RID,
        patch_sha256=hashlib.sha256(_PATCH).hexdigest(),
        elapsed_ms=1,
        input_tokens=None,
        output_tokens=None,
        fixed=None,
        retained=None,
    )
    (dest / "candidate.patch").write_bytes(_PATCH)
    (dest / "receipt.json").write_text(receipt.model_dump_json(), encoding="utf8")
    metrics = TrialMetrics.start(folder, _TASK.id, "standard", False)
    metrics.build = _BUILD
    metrics.request_id = _RID
    (dest / "metrics.json").write_text(metrics.model_dump_json(), encoding="utf8")
    return receipt


def _run(folder: Path) -> None:
    with patch(
        "sys.argv",
        ["swe_eval", "run", folder.name, "--case", _TASK.id, "--arm", "platform", "--execute"],
    ):
        swe_eval.main()


def _cli(*args: str) -> None:
    with patch("sys.argv", ["swe_issues", *args]):
        swe_issues.main()


def test_metrics_archive_and_legacy_read_only(
    folder: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    receipt = _write(folder)
    dest = folder / f"{_TASK.id}-platform"
    receipt.runtime_policy = True
    (dest / "receipt.json").write_text(receipt.model_dump_json(), encoding="utf8")
    path = dest / "metrics.json"
    metrics = TrialMetrics.model_validate_json(path.read_bytes())
    metrics.conditions = metrics.conditions.model_copy(
        update=dict(policy="runtime", standard_tools=True, retrieval="gemma_code")
    )
    path.write_text(metrics.model_dump_json(), encoding="utf8")
    logs = folder.parent / "logs"
    monkeypatch.setattr(swe_trial, "get_llm_log_directory", lambda *_: logs)
    log = logs / "llm.jsonl"
    start, again, finish = [json.loads(line) for line in log.read_text().splitlines()]
    first = dict(again, event="material.read", before_tokens=21, after_tokens=10)
    log.write_text("".join(json.dumps(r) + "\n" for r in (start, first, finish)), encoding="utf8")
    _cli("metrics", folder.name)
    assert "计量覆盖 0/1" in capsys.readouterr().out
    with patch.object(swe_issues, "_LEGACY_REREAD_BUILDS", frozenset({_BUILD})):
        _cli("metrics", folder.name)
        assert "已计量合计 | 1 | 未知 | 0 | 11 | 0 | +11" in capsys.readouterr().out
    rows = [start, first, again, again, finish]
    log.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf8")
    before = path.read_bytes()
    _cli("metrics", folder.name, "--case", _TASK.id)
    assert "已计量合计 | 1 | 未知 | 2 | 11 | 42 | -31" in capsys.readouterr().out
    assert path.read_bytes() == before
    for row in (first, again):
        row.update(role="backend_developer", agent_call_id="d" * 32, item_id="item_1")
    log.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf8")
    metrics.request_id = None
    swe_trial._tokens(_RID, metrics, None)
    metrics.request_id = _RID
    assert metrics.material_usage and metrics.material_usage.total.reread_rate == 1
    path.write_text(metrics.model_dump_json(), encoding="utf8")
    log.unlink()
    with patch.object(swe_issues, "read_trial_events", side_effect=AssertionError):
        _cli("metrics", folder.name)
        assert "已计量合计 | 1 | 1/1 (100.0%) | 2 | 11 | 42 | -31" in capsys.readouterr().out
        with pytest.raises(ValueError, match="重复"):
            swe_issues._metrics([folder.name, folder.name], None)
    assert not issue_store.issue_path().exists()


def test_automatic_pending_grade_and_manual_replay(
    folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with patch.object(swe_eval, "attempt", side_effect=lambda *a, **kw: _write(folder)) as attempt:
        _run(folder)
    attempt.assert_called_once()
    [(record, decision)] = issue_store.list_cases()
    assert decision == "pending" and record.result == "pending"
    assert any(
        e.event == "material.reread" and e.after_tokens == 21 for e in record.timeline.events
    )
    with pytest.raises(ValueError, match="未判分"):
        load_sample(folder, _TASK)
    _cli("mark", _RID, "keep")
    with (
        patch.object(swe_eval, "checks", return_value={"fix": False, "keep": True}) as checks,
        patch("sys.argv", ["swe_eval", "grade", folder.name, "--execute"]),
    ):
        swe_eval.main()
    checks.assert_called_once()
    [(graded, decision)] = issue_store.list_cases()
    assert graded.result == "unresolved" and (graded.fixed, graded.retained) == (0, 1)
    assert decision == "keep" and record.timeline == graded.timeline
    with patch.object(swe_eval, "checks") as checks, patch.object(swe_eval, "attempt") as attempt:
        _cli("sync", folder.name)
        _cli("sync", folder.name, "--case", _TASK.id)
        _cli("list", "--decision", "keep")
    assert _RID in capsys.readouterr().out
    _cli("show", _RID)
    shown = json.loads(capsys.readouterr().out)
    assert shown["decision"] == "keep" and shown["record"]["result"] == "unresolved"
    assert issue_store.list_cases() == [(graded, "keep")]
    checks.assert_not_called()
    attempt.assert_not_called()


def test_failure_after_receipt_cannot_hide_original_error(folder: Path) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        _write(folder)
        raise RuntimeError("original")

    with (
        patch.object(swe_eval, "attempt", side_effect=fail),
        pytest.raises(RuntimeError, match="original"),
    ):
        _run(folder)
    assert len(issue_store.list_cases()) == 1
    with (
        patch.object(swe_eval, "attempt", side_effect=FileExistsError),
        patch.object(swe_eval, "collect_issues") as collect,
        pytest.raises(FileExistsError),
    ):
        _run(folder)
    collect.assert_not_called()


def test_collection_failure_is_visible_and_does_not_rerun(
    folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    attempt = Mock(side_effect=lambda *a, **kw: _write(folder))
    with (
        patch.object(swe_eval, "attempt", attempt),
        patch.object(swe_issues, "save_case", side_effect=OSError("private-error")),
    ):
        _run(folder)
    attempt.assert_called_once()
    err = capsys.readouterr().err
    assert "未采集" in err and "private-error" not in err
    assert (folder / f"{_TASK.id}-platform/receipt.json").is_file()
    assert not issue_store.issue_path().exists()


@pytest.mark.parametrize("bad", ["normal", "prompt", "id", "metrics", "missing", "build"])
def test_mismatched_sources_never_enter_review_store(
    folder: Path, bad: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(folder)
    snapshot = DevelopmentTask(
        request_id=_RID, request=ChatRequest(text=_TASK.prompt), is_evaluation=True
    )
    if bad in ("normal", "prompt", "id"):
        changes: dict[str, dict[str, object]] = {
            "normal": {"is_evaluation": False},
            "prompt": {"request": ChatRequest(text=TASKS[1].prompt)},
            "id": {"request_id": "c" * 32},
        }
        monkeypatch.setattr(
            swe_issues, "read_task_snapshot", lambda rid: snapshot.model_copy(update=changes[bad])
        )
    else:
        path = folder / f"{_TASK.id}-platform/metrics.json"
        if bad == "missing":
            path.unlink()
        else:
            data = json.loads(path.read_bytes())
            data.update({"round_id": "swe-other"} if bad == "metrics" else {"build": "c" * 16})
            path.write_text(json.dumps(data), encoding="utf8")
    assert not swe_issues.collect_issues(folder, _TASK)
    assert issue_store.list_cases() == [] and not issue_store.issue_path().exists()
