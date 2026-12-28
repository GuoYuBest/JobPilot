"""原生独测的宿主检查、文件信箱和阶段证据回归。"""

import os
import subprocess
from pathlib import Path
from typing import Literal

import pytest
from test_pilot_developer import (
    _OTHER,
    _OWNER,
    _PATH,
    _git,
    _ready_test_worktree,
    _test_report,
)
from test_pilot_developer import developer_project as developer_project

from workbench.tools.tool_scope import ToolError
from workbench.workflow import pilot_developer
from workbench.workflow import pilot_test_checks as checks
from workbench.workflow.entry import (
    PilotTesterRun,
    claim_pilot_tester,
    find_pilot_tester_run,
    record_pilot_tester_stage,
)
from workbench.workflow.task_store import TaskConflictError

_TEST = "tests/test_example.py"
_CHECK = checks.PilotApprovedCheck("python", "pytest", (_TEST,))


@pytest.fixture
def run(developer_project: Path) -> PilotTesterRun:
    (developer_project / ".git/info/exclude").write_text(
        "/output/temp/*\n/output/tests/*\n", encoding="utf-8"
    )
    developer = _ready_test_worktree(developer_project)
    return claim_pilot_tester(
        developer_run=developer, check_ids=("python",), authorized=True, role_available=True
    )


def _mailbox(root: Path, session: checks.PilotTestCheckSession) -> Path:
    return root / "output/temp" / session.name


def _record_passed(run: PilotTesterRun, session: checks.PilotTestCheckSession) -> None:
    record_pilot_tester_stage(
        run=run,
        status="passed",
        report=_test_report(run, results=[{"check_id": "python", "outcome": "passed"}]),
        execution_stopped=True,
        report_origin_verified=True,
        verified_results=session.verified_results,
    )


@pytest.mark.parametrize("claim_without_request", [False, True])
def test_preflight_probes_real_mailbox_with_no_task_or_check_execution(
    developer_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    claim_without_request: bool,
) -> None:
    (developer_project / ".git/info/exclude").write_text("/output/tests/*\n", encoding="utf-8")
    directories: list[Path] = []

    def run_probe(name: str, check_id: str) -> bool:
        directories.append(developer_project / "output/tests" / name)
        if claim_without_request:
            return True
        result = checks.main((name, check_id))
        assert capsys.readouterr().out == "passed\n"
        return result == 0

    monkeypatch.setitem(checks._PYTHON, "pytest", lambda *args: pytest.fail("预检执行了真实检查"))
    assert (
        checks.probe_pilot_check_mailbox(developer_project, run_probe) is not claim_without_request
    )
    assert len(directories) == 1 and not directories[0].exists()


@pytest.mark.parametrize("sandbox_mailbox", [False, True])
def test_approved_cli_request_is_checked_once_and_supplies_stage_evidence(
    developer_project: Path,
    run: PilotTesterRun,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    sandbox_mailbox: bool,
) -> None:
    executions = []

    def pytest_passed(root: Path, targets: list[str]) -> str:
        executions.append((root, targets))
        return f"{_TEST}: 2 passed"

    monkeypatch.setitem(checks._PYTHON, "pytest", pytest_passed)
    assert _git(developer_project, "rev-parse", "HEAD^{tree}") != run.candidate_tree
    with checks.open_pilot_test_checks(run, (_CHECK,), sandbox_mailbox=sandbox_mailbox) as session:
        directory = (
            developer_project / "output" / ("tests" if sandbox_mailbox else "temp") / session.name
        )
        assert directory.is_dir()
        with pytest.raises(TaskConflictError):
            session.activate()
        with pytest.raises(RuntimeError):
            _record_passed(run, session)
        (directory / "request-unknown").touch()
        record_pilot_tester_stage(run=run, status="started")
        session.activate()
        assert checks.main((session.name, _CHECK.check_id)) == 0
        assert capsys.readouterr().out == "passed\n"
        (directory / f"request-{_CHECK.check_id.encode().hex()}").unlink()
        assert checks.main((session.name, _CHECK.check_id)) == 0
        assert checks.main((session.name, _CHECK.check_id)) == 2
        assert executions == [(developer_project, [_TEST])]
    assert not directory.exists()
    _record_passed(run, session)
    snapshot = find_pilot_tester_run(task_id=run.task_id)
    assert snapshot is not None and snapshot.state == "passed"
    assert snapshot.results == session.verified_results


def test_unknown_requests_and_forged_echo_cannot_supply_host_evidence(
    developer_project: Path, run: PilotTesterRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    executions = []

    def unexpected(*args: object) -> str:
        executions.append(args)
        return f"{_TEST}: 1 passed"

    monkeypatch.setitem(checks._PYTHON, "pytest", unexpected)
    with checks.open_pilot_test_checks(run, (_CHECK,)) as session:
        directory = _mailbox(developer_project, session)
        (directory / f"reply-{_CHECK.check_id.encode().hex()}-passed").touch()
        record_pilot_tester_stage(run=run, status="started")
        session.activate()
        monkeypatch.setattr(checks, "_REPLY_SECONDS", 0.05)
        assert checks.main((session.name, "unapproved")) == 2
    assert session.verified_results == ()
    assert not executions
    with pytest.raises(ValueError, match="逐项"):
        _record_passed(run, session)


def test_checks_are_bound_to_exact_run_owner_and_current_candidate(
    developer_project: Path, run: PilotTesterRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    wrong_run = run.model_copy(update={"call_id": _OTHER})
    with pytest.raises(TaskConflictError), checks.open_pilot_test_checks(wrong_run, (_CHECK,)):
        pytest.fail("调用失配")
    with checks.open_pilot_test_checks(run, (_CHECK,)) as session:
        with pytest.raises(RuntimeError), checks.open_pilot_test_checks(run, (_CHECK,)):
            pytest.fail("同一调用不得并行打开第二个信箱")
        record_pilot_tester_stage(run=run, status="started")
        monkeypatch.setenv("CODEX_THREAD_ID", _OTHER)
        with pytest.raises(PermissionError):
            session.activate()
        monkeypatch.setenv("CODEX_THREAD_ID", _OWNER)

        def pytest_changes_candidate(root: Path, targets: list[str]) -> str:
            (root / _PATH).write_text("changed during verification", encoding="utf-8")
            return f"{_TEST}: 1 passed"

        monkeypatch.setitem(checks._PYTHON, "pytest", pytest_changes_candidate)
        session.activate()
        assert checks.main((session.name, _CHECK.check_id)) == 0
    assert [result.outcome for result in session.verified_results] == ["unverified"]
    with pytest.raises(ValueError, match="逐项"):
        _record_passed(run, session)


def test_mailbox_rejects_unsafe_names_targets_and_nonempty_or_linked_markers(
    developer_project: Path,
    run: PilotTesterRun,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    check = checks.PilotApprovedCheck("python", "pytest", ("../tests/test_example.py",))
    with pytest.raises(ValueError, match="目标"), checks.open_pilot_test_checks(run, (check,)):
        pytest.fail("相对路径越界")
    outside = tmp_path / "outside"
    outside.touch()

    executions = []

    def unexpected(*args: object) -> str:
        executions.append(args)
        return f"{_TEST}: 1 passed"

    monkeypatch.setitem(checks._PYTHON, "pytest", unexpected)
    with checks.open_pilot_test_checks(run, (_CHECK,)) as session:
        directory = _mailbox(developer_project, session)
        key = _CHECK.check_id.encode().hex()
        request = directory / f"request-{key}"
        os.link(outside, request)
        record_pilot_tester_stage(run=run, status="started")
        session.activate()
        assert checks.main(("../" + session.name, _CHECK.check_id)) == 2
        assert checks.main((session.name, "../python")) == 2
        request.unlink()
        request.write_bytes(b"x" * 4096)
        assert checks.main((session.name, _CHECK.check_id)) == 2
    assert outside.exists() and outside.stat().st_nlink == 1
    assert session.verified_results == ()
    assert not executions


def test_cli_rejects_redirected_mailbox_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "fixture"
    parent = root / "output"
    parent.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    name = "pilot-checks-" + "a" * 32
    session = outside / name
    session.mkdir()
    redirect = parent / "temp"
    if os.name == "nt":
        system_root = os.environ["SystemRoot"]
        subprocess.run(
            [
                str(Path(system_root) / "System32/cmd.exe"),
                "/d",
                "/c",
                "mklink",
                "/j",
                str(redirect),
                str(outside),
            ],
            env={"SystemRoot": system_root},
            timeout=10,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    else:
        redirect.symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(pilot_developer, "_ROOT", root)
    try:
        assert checks.main((name, "python")) == 2
        assert not list(session.iterdir())
    finally:
        if os.name == "nt":
            redirect.rmdir()
        else:
            redirect.unlink()


@pytest.mark.parametrize(
    ("reply", "outcome"),
    [
        (f"{_TEST}: 1 passed, 1 skipped", "unverified"),
        (f"{_TEST}: 1 passed, 1 xfailed", "unverified"),
        (f"{_TEST}: 1 passed, 1 xpassed", "unverified"),
        (f"{_TEST}: 1 passed, 1 deselected", "unverified"),
        ("", "unverified"),
        (ToolError("check_failed", "1 failed, 1 skipped", 1), "failed"),
        (ToolError("check_failed", "1 error", 2), "unverified"),
        (ToolError("check_failed", "1 skipped", 0), "unverified"),
        (ToolError("timeout"), "unverified"),
    ],
)
def test_pytest_outcomes_are_classified_from_fixed_tool_results(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reply: str | ToolError,
    outcome: str,
) -> None:
    def execute(root: Path, targets: list[str]) -> str:
        if isinstance(reply, ToolError):
            raise reply
        return reply

    monkeypatch.setitem(checks._PYTHON, "pytest", execute)
    assert checks._execute_check(tmp_path, _CHECK) == outcome


@pytest.mark.parametrize("expected_step", ["tests", "types", "build"])
def test_frontend_check_uses_only_fixed_step(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    expected_step: Literal["tests", "types", "build"],
) -> None:
    operations: dict[str, checks.CheckOperation] = {
        "tests": "frontend_tests",
        "types": "frontend_types",
        "build": "frontend_build",
    }

    def execute(root: Path, *, step: str) -> str:
        assert root == tmp_path
        assert step == expected_step
        digest = "a" * 64
        reports = {
            "tests": "Node OK: 2 files, 4 passed",
            "types": "tsc OK",
            "build": f"Vite OK: 2 assets, 100 bytes, sha256={digest}",
        }
        return reports[step] + f"\nsource={digest}"

    monkeypatch.setattr(checks, "verify_frontend", execute)
    check = checks.PilotApprovedCheck("frontend", operations[expected_step])
    assert checks._execute_check(tmp_path, check) == "passed"


def test_frontend_type_diagnostic_is_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def execute(root: Path, *, step: str) -> str:
        raise ToolError("check_failed", "tsc 类型检查未通过", 2)

    monkeypatch.setattr(checks, "verify_frontend", execute)
    check = checks.PilotApprovedCheck("frontend", "frontend_types")
    assert checks._execute_check(tmp_path, check) == "failed"
