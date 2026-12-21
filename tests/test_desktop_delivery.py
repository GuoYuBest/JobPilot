"""桌面登记只使用虚构输入、临时仓库和临时 SQLite。"""

import hashlib
import io
import json
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError
from test_development import (
    _AUDIT,
    _BACKEND_TASK,
    _DOCUMENT,
    _PASSED,
    _completed,
    _decision,
    _development_plan,
)

from backend.config.settings import DevelopmentSettings
from workbench.agents import Role
from workbench.models.codex_workspace import CHILD_MARKER
from workbench.workflow import confirm_delivery, desktop_delivery
from workbench.workflow.chat_request import ChatRequest
from workbench.workflow.delivery import DeliveryReceipt
from workbench.workflow.desktop_delivery import (
    DesktopRegistration,
    main,
    read_desktop_deliveries,
    record_desktop_delivery,
)
from workbench.workflow.intent.task_state import TaskState
from workbench.workflow.intent.work_plan import RequirementAnalysis
from workbench.workflow.task_store import DevelopmentTask, TaskConflictError, open_task_store


@pytest.fixture
def task_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "development.sqlite3"
    monkeypatch.setattr("workbench.workflow.task_store._get_task_path", lambda: path)
    return path


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        [
            "git",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.test",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.hooksPath=.git/fixture-hooks",
            *args,
        ],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    ).stdout.strip()


@pytest.fixture
def commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, task_path: Path) -> str:
    repo = tmp_path / "checkout"
    repo.mkdir()
    monkeypatch.chdir(repo)
    monkeypatch.setattr(desktop_delivery, "_ROOT", repo)
    monkeypatch.setattr(confirm_delivery, "_ROOT", repo)
    monkeypatch.setattr(
        desktop_delivery, "get_development_settings", lambda: DevelopmentSettings(enabled=True)
    )
    monkeypatch.delenv(CHILD_MARKER, raising=False)
    monkeypatch.setenv("CODEX_THREAD_ID", uuid4().hex)
    _git(repo, "init", "--object-format=sha1")
    (repo / "item.txt").write_text("fixture", encoding="utf-8")
    _git(repo, "add", "item.txt")
    _git(repo, "commit", "-m", "fixture")
    return _git(repo, "rev-parse", "HEAD")


def _registration(commit_id: str, **updates: object) -> DesktopRegistration:
    values = {
        "commit_id": commit_id,
        "summary": "调整列表加载",
        "python_tests": 12,
        "review_passed": True,
        "real_task": True,
    }
    return DesktopRegistration.model_validate(values | updates)


def test_read_desktop_deliveries_never_creates_or_upgrades_store(task_path: Path) -> None:
    assert read_desktop_deliveries() == ([], 0)
    assert not task_path.exists()
    with open_task_store() as db:
        baseline = task_path.read_bytes()
        assert read_desktop_deliveries() == ([], 0)
        assert db.total_changes == 0
    assert read_desktop_deliveries() == ([], 0)
    assert task_path.read_bytes() == baseline


def test_record_is_idempotent_and_independent_of_workbench(commit: str) -> None:
    request = _registration(commit)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = executor.map(record_desktop_delivery, (request, request))
    receipt = first[0]
    assert {first[1], second[1]} == {True, False}
    assert receipt == second[0]
    assert read_desktop_deliveries() == ([receipt], 0)
    assert receipt.model_dump(mode="json") == {
        "commit_id": commit,
        "summary": "调整列表加载",
        "python_tests": 12,
        "frontend_tests": None,
        "browser_verified": None,
        "review_passed": True,
        "recorded_at": receipt.recorded_at.isoformat().replace("+00:00", "Z"),
    }
    with pytest.raises(TaskConflictError):
        record_desktop_delivery(_registration(commit, python_tests=13))
    assert read_desktop_deliveries() == ([receipt], 0)
    with open_task_store() as db:
        assert db.execute("SELECT COUNT(*) FROM tasks").fetchone() == (0,)


def test_malformed_rows_do_not_hide_valid_receipt(commit: str) -> None:
    receipt, _ = record_desktop_delivery(_registration(commit))
    incomplete = receipt.model_dump(mode="json", exclude={"browser_verified"})
    snapshot = json.dumps(incomplete)
    with open_task_store() as db:
        db.execute(
            "INSERT INTO desktop_deliveries VALUES (?, CAST(? AS TEXT), ?)",
            ("1" * 40, b"\xff", hashlib.sha256(b"\xff").digest()),
        )
        db.execute(
            "INSERT INTO desktop_deliveries VALUES (?, ?, ?)",
            ("2" * 40, snapshot, hashlib.sha256(snapshot.encode()).digest()),
        )
    assert read_desktop_deliveries() == ([receipt], 2)


def test_confirmed_workbench_commit_cannot_be_registered_as_desktop(commit: str) -> None:
    document = RequirementAnalysis.model_validate_json(json.dumps(_DOCUMENT)).to_document()
    state = TaskState.model_validate_json(
        json.dumps(
            {
                "status": "completed",
                "decision": json.loads(_decision("execution", Role.BACKEND_DEVELOPER)),
                "document": document.model_dump(),
                "breakdown": json.loads(_development_plan(_BACKEND_TASK)),
                "dispatch_runs": [],
                "reports": [json.loads(_completed("fixture")), json.loads(_PASSED)],
                "review": json.loads(_AUDIT),
            }
        )
    )
    workbench = DevelopmentTask(
        request_id=uuid4().hex,
        revision=2,
        request=ChatRequest(text="虚构工作台开发"),
        state=state,
        delivery=DeliveryReceipt(revision=1, commit_id=commit, checked_ids=(1, 2)),
    )
    snapshot = workbench.model_dump_json()
    with open_task_store() as db:
        db.execute(
            "INSERT INTO tasks VALUES (?, 2, ?, ?)",
            (workbench.request_id, snapshot, hashlib.sha256(snapshot.encode()).digest()),
        )
        db.execute("INSERT INTO tasks VALUES (?, 2, '{}', ?)", (uuid4().hex, b"bad"))
    with pytest.raises(TaskConflictError):
        record_desktop_delivery(_registration(commit))
    assert read_desktop_deliveries() == ([], 0)


def test_wrong_head_empty_commit_and_forbidden_entry_do_not_open_store(
    commit: str, task_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = _registration(commit)
    with pytest.raises(ValueError):
        record_desktop_delivery(_registration("0" * 40))
    assert not task_path.exists()
    with monkeypatch.context() as guard:
        guard.setenv(CHILD_MARKER, "1")
        with pytest.raises(PermissionError):
            record_desktop_delivery(request)
    with monkeypatch.context() as guard:
        guard.setattr(desktop_delivery, "in_evaluation", lambda: True)
        with pytest.raises(PermissionError):
            record_desktop_delivery(request)
    with monkeypatch.context() as guard:
        guard.delenv("CODEX_THREAD_ID")
        with pytest.raises(PermissionError):
            record_desktop_delivery(request)
    with monkeypatch.context() as guard:
        guard.setattr(
            desktop_delivery,
            "get_development_settings",
            lambda: DevelopmentSettings(enabled=True, auto_route=True),
        )
        with pytest.raises(PermissionError):
            record_desktop_delivery(request)
    assert not task_path.exists()
    repo = Path.cwd()
    _git(repo, "commit", "--allow-empty", "-m", "empty fixture")
    with pytest.raises(ValueError):
        record_desktop_delivery(_registration(_git(repo, "rev-parse", "HEAD")))
    assert not task_path.exists()


@pytest.mark.parametrize(
    "changes",
    [
        {"python_tests": None},
        {"python_tests": 0},
        {"frontend_tests": True},
        {"browser_verified": 1},
        {"review_passed": 1},
        {"real_task": 1},
        {"summary": "两行\n内容"},
        {"summary": "fixture@example.test"},
        {"summary": ""},
        {"summary": "界面" * 121},
        {"recorded_at": "2026-01-01T01:00:00Z"},
    ],
)
def test_registration_rejects_shaped_but_unconfirmed_evidence(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        _registration("1" * 40, **changes)


def test_unsupported_and_duplicate_stdin_returns_no_input(
    task_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["desktop_delivery"])
    data = b'{"private_fixture": "x", "private_fixture": "y"}'
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))
    assert main() == 1
    assert json.loads(capsys.readouterr().out) == {"status": "rejected"}
    assert not task_path.exists()


def test_cli_records_current_commit_from_stdin(
    commit: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["desktop_delivery"])
    request = _registration(commit, python_tests=None, frontend_tests=8, browser_verified=True)
    monkeypatch.setattr(
        sys, "stdin", io.TextIOWrapper(io.BytesIO(request.model_dump_json().encode("utf-8")))
    )
    assert main() == 0
    response = json.loads(capsys.readouterr().out)
    assert response["status"] == "recorded"
    assert response["delivery"]["commit_id"] == commit
    assert response["delivery"]["frontend_tests"] == 8
    assert response["delivery"]["browser_verified"] is True


def test_damaged_duplicate_cannot_be_replaced(commit: str) -> None:
    request = _registration(commit)
    record_desktop_delivery(request)
    with open_task_store() as db:
        db.execute("UPDATE desktop_deliveries SET digest = ?", (b"invalid",))
    with pytest.raises(sqlite3.DatabaseError):
        record_desktop_delivery(request)
    assert read_desktop_deliveries() == ([], 1)
