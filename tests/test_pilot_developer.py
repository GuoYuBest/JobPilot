"""原生开发 Agent 的同号认领、回执、持久占用和 Git 验收。"""

import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Literal
from unittest.mock import patch

import pytest

from backend.config import DevelopmentLogSettings, DevelopmentSettings
from workbench.agents.pilot import PilotDecision
from workbench.logger import shutdown_llm_logging
from workbench.workflow.entry import (
    PilotDeveloperRun,
    claim_pilot_developer,
    find_pilot_developer_run,
    record_pilot_codex_stage,
    record_pilot_developer_stage,
    review_pilot_manager,
)
from workbench.workflow.intent.task_state import WorkspaceBusyError
from workbench.workflow.pilot_submissions import (
    record_pilot_planning_status,
    reserve_pilot_submission,
)
from workbench.workflow.task_store import TaskConflictError
from workbench.workflow.workspace_write import release_stopped_workspace, workspace_write

_TASK_ID = "a" * 32
_SUBMISSION = "b" * 32
_OTHER = "c" * 32
_OWNER = "d" * 32
_PATH = "README.md"
_FINISH = PilotDecision(task_id=_TASK_ID, action="finish", reason="模拟规划通过")
_DISPATCH = PilotDecision(task_id=_TASK_ID, action="plan", reason="模拟分派")
_MANAGER = json.dumps(
    {
        "task_id": _TASK_ID,
        "status": "ready",
        "summary": "模拟目标",
        "steps": ["更正已授权文档"],
        "acceptance": ["检查已授权文档"],
    }
)


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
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
        check=True,
        timeout=10,
        env={key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")},
    )
    return result.stdout.decode().strip()


def _commit_file(root: Path, path: str, text: str) -> str:
    (root / path).write_text(text, encoding="utf-8")
    _git(root, "add", "--", path)
    _git(root, "commit", "-m", "fixture")
    return _git(root, "rev-parse", "HEAD")


@pytest.fixture
def developer_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    root = tmp_path / "project"
    root.mkdir()
    _git(root, "init", "--object-format=sha1")
    _commit_file(root, _PATH, "before")
    monkeypatch.setattr(
        "workbench.workflow.task_store._get_task_path", lambda: tmp_path / "tasks.sqlite3"
    )
    monkeypatch.setattr("workbench.workflow.pilot_developer._ROOT", root)
    monkeypatch.setattr(
        "backend.config._development",
        DevelopmentSettings(enabled=True, logging=DevelopmentLogSettings(directory=tmp_path)),
    )
    monkeypatch.delenv("JOBPILOT_CODEX_CHILD", raising=False)
    monkeypatch.setenv("CODEX_THREAD_ID", _OWNER)
    assert reserve_pilot_submission(_OWNER, _SUBMISSION, _TASK_ID) is None
    record_pilot_planning_status(_OWNER, _TASK_ID, "decision_recorded")
    try:
        yield root
    finally:
        shutdown_llm_logging()


def _approve() -> PilotDecision:
    with patch("workbench.workflow.entry._invoke_pilot", return_value=_FINISH) as invoke:
        decision = review_pilot_manager("模拟", dispatch=_DISPATCH, report=_MANAGER)
    assert invoke.call_args.kwargs["allowed_actions"] == frozenset({"stop", "clarify", "finish"})
    return decision


def _claim(
    decision: PilotDecision = _FINISH,
    *,
    authorized: bool = True,
    role_available: bool = True,
    manager_report: str = _MANAGER,
) -> PilotDeveloperRun:
    return claim_pilot_developer(
        decision=decision,
        manager_report=manager_report,
        authorized=authorized,
        role_available=role_available,
        allowed_paths=(_PATH,),
    )


def _receipt(run: PilotDeveloperRun, **updates: object) -> str:
    return json.dumps(
        {
            "task_id": run.task_id,
            "call_id": run.call_id,
            "status": "ready",
            "summary": "模拟回执原文",
            "changed_paths": [_PATH],
            "checks": ["模拟自检通过"],
            "reuse_review": {
                "checks": [
                    {
                        "source": "project",
                        "interface": "现有项目文档",
                        "decision": "reused",
                        "reason": "只更新现有段落",
                        "verification": "检查当前文档差异",
                    }
                ],
                "langchain_not_applicable_reason": "本次仅修改文档，不调用模型接口",
            },
        }
        | updates
    )


def _status(run: PilotDeveloperRun, status: Literal["ready", "failed", "interrupted"]) -> None:
    record_pilot_developer_stage(
        run=run,
        status=status,
        execution_stopped=True,
        report=_receipt(run) if status == "ready" else None,
    )


def _complete(run: PilotDeveloperRun, commit_id: str) -> None:
    record_pilot_developer_stage(
        run=run,
        status="completed",
        execution_stopped=True,
        independent_tests_passed=True,
        review_passed=True,
        commit_id=commit_id,
    )


def test_developer_claim_refuses_missing_and_unmatched_review(
    developer_project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(PermissionError, match="复核"):
        _claim()
    decision = _approve()
    with pytest.raises(ValueError, match="授权"):
        _claim(decision, authorized=False)
    with pytest.raises(ValueError, match="角色"):
        _claim(decision, role_available=False)
    with pytest.raises(TaskConflictError, match="复核"):
        _claim(decision.model_copy(update={"reason": "伪造的同号审批"}))
    different = json.loads(_MANAGER)
    different["steps"] = ["未复核的修改"]
    with pytest.raises(TaskConflictError, match="复核"):
        _claim(decision, manager_report=json.dumps(different))
    with monkeypatch.context() as env:
        env.setenv("CODEX_THREAD_ID", _OTHER)
        with pytest.raises(PermissionError, match="归属"):
            _claim(decision)
        assert find_pilot_developer_run(task_id=_TASK_ID) is None
    with monkeypatch.context() as env:
        env.setenv("JOBPILOT_CODEX_CHILD", "1")
        with pytest.raises(RuntimeError, match="显式调用"):
            _claim(decision)
    assert find_pilot_developer_run(task_id=_TASK_ID) is None
    with workspace_write(developer_project, _OTHER):
        with pytest.raises(WorkspaceBusyError):
            _claim(decision)
    assert _claim(decision).task_id == _TASK_ID


def test_developer_receipt_and_delivery_need_actual_stage_and_new_commit(
    developer_project: Path,
    tmp_path: Path,
) -> None:
    decision = _approve()
    run = _claim(decision)
    assert find_pilot_developer_run(task_id=_TASK_ID) == run
    with pytest.raises(TaskConflictError, match="接手"):
        _claim(decision)
    with pytest.raises(TaskConflictError, match="认领"):
        record_pilot_codex_stage(decision=decision, status="started", authorized=True)
    with pytest.raises(WorkspaceBusyError), workspace_write(developer_project, _OTHER):
        pytest.fail("开发认领后不能启动其他工作区写入")
    with pytest.raises(TaskConflictError, match="阶段"):
        _status(run, "ready")
    record_pilot_developer_stage(run=run, status="started")
    for bad in (
        _receipt(run, call_id=_OTHER),
        _receipt(run, changed_paths=["../README.md"]),
        _receipt(run, changed_paths=["other.md"]),
        _receipt(run, changed_paths=["readme.md"]),
        _receipt(run, checks=[]),
        _receipt(run, reuse_review=None),
        _receipt(run, reuse_review={"checks": [], "langchain_not_applicable_reason": "无"}),
        _receipt(run)[:-1] + ',"status":"ready"}',
    ):
        with pytest.raises(ValueError):
            record_pilot_developer_stage(
                run=run, status="ready", report=bad, execution_stopped=True
            )
    _status(run, "ready")
    base = _git(developer_project, "rev-parse", "HEAD")
    with pytest.raises(ValueError, match="新|本次任务"):
        _complete(run, base)
    new_commit = _commit_file(developer_project, _PATH, "after")
    with pytest.raises(ValueError, match="独立"):
        record_pilot_developer_stage(
            run=run,
            status="completed",
            execution_stopped=True,
            commit_id=new_commit,
        )
    with pytest.raises(WorkspaceBusyError), workspace_write(developer_project, _OTHER):
        pytest.fail("等待独立验收时不能启动其他工作区写入")
    _complete(run, new_commit)
    with workspace_write(developer_project, _OTHER):
        pass
    with pytest.raises(TaskConflictError, match="阶段"):
        _complete(run, new_commit)
    log_text = (tmp_path / "llm.jsonl").read_text("utf-8")
    rows = [json.loads(line) for line in log_text.splitlines()]
    assert [(row["request_id"], row["event"]) for row in rows] == [
        (_TASK_ID, f"pilot.developer.{stage}")
        for stage in ("claimed", "started", "ready", "completed")
    ]
    assert run.call_id not in log_text
    assert "模拟回执原文" not in log_text


def test_developer_rejects_delivery_of_unreported_files(developer_project: Path) -> None:
    run = _claim(_approve())
    record_pilot_developer_stage(run=run, status="started")
    _status(run, "ready")
    _commit_file(developer_project, _PATH, "valid")
    wrong = _commit_file(developer_project, "other.md", "out of scope")
    with pytest.raises(ValueError, match="范围"):
        record_pilot_developer_stage(
            run=run,
            status="completed",
            execution_stopped=True,
            independent_tests_passed=True,
            review_passed=True,
            commit_id=wrong,
        )


def test_developer_missing_launch_log_preserves_claim_and_requires_confirmed_release(
    developer_project: Path,
) -> None:
    decision = _approve()
    with (
        patch("workbench.workflow.pilot_developer.log_pilot_stage", side_effect=OSError),
        pytest.raises(OSError),
    ):
        _claim(decision)
    run = find_pilot_developer_run(task_id=_TASK_ID)
    assert run is not None
    with pytest.raises(TaskConflictError, match="接手"):
        _claim(decision)
    with pytest.raises(ValueError, match="已结束"):
        record_pilot_developer_stage(run=run, status="interrupted")
    with pytest.raises(WorkspaceBusyError), workspace_write(developer_project, _OTHER):
        pytest.fail("启动结果未知仍须保留占用")
    assert release_stopped_workspace(developer_project, _TASK_ID)
    with workspace_write(developer_project, _OTHER):
        pass
    with pytest.raises(TaskConflictError, match="接手"):
        _claim(decision)


def test_developer_cannot_claim_after_original_direct_route(developer_project: Path) -> None:
    decision = _approve()
    record_pilot_codex_stage(decision=decision, status="started", authorized=True)
    with pytest.raises(TaskConflictError, match="接手"):
        _claim(decision)


def test_developer_blocked_report_releases_workspace_but_does_not_reopen_task(
    developer_project: Path,
) -> None:
    decision = _approve()
    run = _claim(decision)
    record_pilot_developer_stage(run=run, status="started")
    record_pilot_developer_stage(
        run=run,
        status="blocked",
        report=_receipt(run, status="blocked", changed_paths=[], checks=[], reuse_review=None),
        execution_stopped=True,
    )
    with workspace_write(developer_project, _OTHER):
        pass
    with pytest.raises(TaskConflictError, match="接手"):
        _claim(decision)
    with pytest.raises(TaskConflictError, match="阶段"):
        _status(run, "ready")


def test_developer_claim_is_one_across_processes(developer_project: Path, tmp_path: Path) -> None:
    decision = _approve()
    script = """
import sys
from pathlib import Path
from unittest.mock import patch
from backend.config import DevelopmentLogSettings, DevelopmentSettings
from workbench.agents.pilot import PilotDecision
from workbench.workflow.entry import claim_pilot_developer
from workbench.workflow.task_store import TaskConflictError

directory, root = map(Path, sys.argv[1:3])
decision = PilotDecision.model_validate_json(sys.argv[3])
with (
    patch("workbench.workflow.task_store._get_task_path", return_value=directory / "tasks.sqlite3"),
    patch("workbench.workflow.pilot_developer._ROOT", root),
    patch("backend.config._development", DevelopmentSettings(
        enabled=True, logging=DevelopmentLogSettings(directory=directory)
    )),
):
    if sys.stdin.read() != "go":
        raise SystemExit(4)
    try:
        run = claim_pilot_developer(
            decision=decision, manager_report=sys.argv[4],
            authorized=True, role_available=True, allowed_paths=("README.md",),
        )
        print(run.model_dump_json())
    except TaskConflictError:
        print("already-claimed")
"""
    child_env = {
        key: os.environ[key]
        for key in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR")
        if key in os.environ
    } | {"CODEX_THREAD_ID": _OWNER}
    command = [
        sys.executable,
        "-c",
        script,
        str(tmp_path),
        str(developer_project),
        decision.model_dump_json(),
        _MANAGER,
    ]
    with (
        subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=child_env,
        ) as first,
        subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=child_env,
        ) as second,
    ):
        try:
            for worker in (first, second):
                assert worker.stdin is not None
                worker.stdin.write(b"go")
                worker.stdin.close()
                worker.stdin = None
            outputs = [worker.communicate(timeout=30)[0].strip() for worker in (first, second)]
            assert first.returncode == second.returncode == 0
        finally:
            for worker in (first, second):
                if worker.poll() is None:
                    worker.kill()
    assert outputs.count(b"already-claimed") == 1
    run = PilotDeveloperRun.model_validate_json(next(s for s in outputs if s != b"already-claimed"))
    assert find_pilot_developer_run(task_id=_TASK_ID) == run
