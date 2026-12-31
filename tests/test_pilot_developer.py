"""原生开发 Agent 的同号认领、回执、持久占用和 Git 验收。"""

import json
import os
import sqlite3
import subprocess
import sys
import tomllib
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Literal
from unittest.mock import patch

import pytest

from backend.config import DevelopmentLogSettings, DevelopmentSettings, get_development_settings
from workbench.agents.pilot import PilotDecision
from workbench.agents.pilot_tester import (
    PilotTestResult,
    pilot_tester_description,
    pilot_tester_role_args,
)
from workbench.logger import shutdown_llm_logging
from workbench.models import codex_catalog
from workbench.workflow import pilot_developer
from workbench.workflow.agent_settings import RoleId, RoleSettings, get_task_agent_settings
from workbench.workflow.entry import (
    PilotDeveloperRun,
    PilotDevelopmentHandoff,
    PilotTesterRun,
    claim_pilot_developer,
    claim_pilot_repair,
    claim_pilot_tester,
    find_pilot_developer_run,
    find_pilot_tester_run,
    preflight_pilot_development,
    record_pilot_codex_stage,
    record_pilot_developer_stage,
    record_pilot_tester_stage,
    review_pilot_manager,
    review_pilot_test_failure,
    verify_pilot_developer_launch,
)
from workbench.workflow.intent.task_state import WorkspaceBusyError
from workbench.workflow.pilot_developer import _current_commit
from workbench.workflow.pilot_submissions import (
    record_pilot_planning_status,
    reserve_pilot_submission,
)
from workbench.workflow.pilot_test_checks import PilotApprovedCheck, open_pilot_test_checks
from workbench.workflow.task_store import TaskConflictError, lock_task_store
from workbench.workflow.workspace_write import release_stopped_workspace, workspace_write

_TASK_ID = "a" * 32
_SUBMISSION = "b" * 32
_OTHER = "c" * 32
_OWNER = "d" * 32
_PATH = "README.md"
_CHECKS = ("python", "frontend")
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
        DevelopmentSettings(
            enabled=True, allow_writes=True, logging=DevelopmentLogSettings(directory=tmp_path)
        ),
    )
    monkeypatch.delenv("JOBPILOT_CODEX_CHILD", raising=False)
    monkeypatch.setenv("CODEX_THREAD_ID", _OWNER)
    assert reserve_pilot_submission(_OWNER, _SUBMISSION, _TASK_ID) is None
    # 这条无初始决定的历史登记用于升级兼容回归。研发图另行登记新任务，执行完整场景签收。
    with lock_task_store() as db, db:
        db.execute(
            "UPDATE pilot_submissions SET scenario_required=0,targets_required=0 WHERE task_id=?",
            (_TASK_ID,),
        )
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
    handoff: PilotDevelopmentHandoff | None = None,
) -> PilotDeveloperRun:
    return claim_pilot_developer(
        decision=decision,
        manager_report=manager_report,
        authorized=authorized,
        role_available=role_available,
        allowed_paths=(_PATH,),
        handoff=_handoff() if handoff is None else handoff,
    )


def _handoff(allowed_paths: tuple[str, ...] = (_PATH,)) -> PilotDevelopmentHandoff:
    return PilotDevelopmentHandoff(
        task_id=_TASK_ID,
        baseline_commit=_current_commit(),
        goal="模拟目标",
        scope="更正已授权文档",
        acceptance=("检查已授权文档",),
        entry_paths=(_PATH,),
        caller_paths=(_PATH,),
        allowed_paths=allowed_paths,
    )


def _direct(decision: PilotDecision, handoff: PilotDevelopmentHandoff) -> None:
    record_pilot_codex_stage(
        decision=decision,
        status="started",
        authorized=True,
        manager_report=_MANAGER,
        handoff=handoff,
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


def _claim_test(run: PilotDeveloperRun) -> PilotTesterRun:
    return claim_pilot_tester(
        developer_run=run, check_ids=_CHECKS, authorized=True, role_available=True
    )


def _checks(
    *, outcome: Literal["passed", "failed", "unverified"] = "passed"
) -> tuple[PilotTestResult, ...]:
    return tuple(PilotTestResult(check_id=name, outcome=outcome) for name in _CHECKS)


def _test_report(run: PilotTesterRun, **updates: object) -> str:
    return json.dumps(
        {
            **run.model_dump(mode="json", exclude={"check_ids"}),
            "status": "passed",
            "results": [item.model_dump() for item in _checks()],
            **updates,
        }
    )


def _pass_test(run: PilotTesterRun) -> None:
    record_pilot_tester_stage(
        run=run,
        status="passed",
        execution_stopped=True,
        report_origin_verified=True,
        report=_test_report(run),
        verified_results=_checks(),
    )


def _ready_test_worktree(root: Path) -> PilotDeveloperRun:
    run = _claim(_approve())
    record_pilot_developer_stage(run=run, status="started")
    (root / _PATH).write_text("candidate", encoding="utf-8")
    _status(run, "ready")
    return run


def test_native_tester_uses_fixed_role_overrides() -> None:
    flag, description, second_flag, configuration = pilot_tester_role_args()
    assert flag == second_flag == "-c"
    description_data = tomllib.loads(description)
    configured_file = Path(tomllib.loads(configuration)["agents"]["pilot_tester"]["config_file"])
    assert (
        configured_file
        == Path(__file__).resolve().parents[1] / "workbench/agents/pilot-tester.toml"
    )
    source = tomllib.loads(configured_file.read_text("utf-8"))
    assert description_data == {"agents": {"pilot_tester": {"description": source["description"]}}}
    assert not any(source["features"].values())


def test_project_codex_registers_both_execution_roles() -> None:
    root = Path(__file__).resolve().parents[1]
    project_config = root / ".codex/config.toml"
    roles = tomllib.loads(project_config.read_text("utf-8"))["agents"]
    for role, filename in (
        ("pilot_developer", "pilot-developer.toml"),
        ("pilot_tester", "pilot-tester.toml"),
    ):
        agent = roles[role]
        definition = (project_config.parent / agent["config_file"]).resolve()
        assert definition == root / "workbench/agents" / filename
        assert tomllib.loads(definition.read_text("utf-8"))["developer_instructions"].strip()
    assert roles["pilot_tester"]["description"] == pilot_tester_description()


def _disable_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    # 保留夹具的隔离日志目录。
    settings = get_development_settings().model_copy(update={"allow_writes": False})
    monkeypatch.setattr("backend.config._development", settings)


def _freeze_roles(*roles: RoleId) -> None:
    """仅替换夹具快照，当前设置保持默认。"""
    frozen = get_task_agent_settings(_TASK_ID)
    assert frozen
    frozen.roles.update(dict.fromkeys(roles, RoleSettings(model="gpt-test", effort="high")))
    with lock_task_store() as db, db:
        db.execute(
            "UPDATE pilot_agent_settings SET snapshot=? WHERE task_id=?",
            (frozen.model_dump_json(), _TASK_ID),
        )


def test_preflight_before_review_checks_paths_without_claim_or_approval(
    developer_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handoff = _handoff(("workbench/workflow/planned.md",))

    def check(**updates: object) -> None:
        preflight_pilot_development(handoff=handoff.model_copy(update=updates))

    with lock_task_store() as db:
        before = tuple(db.iterdump())
    check()
    assert not (developer_project / "workbench").exists()
    with pytest.raises(ValueError, match="仓库相对文件"):
        check(allowed_paths=("workbench/docs/planned.md",))
    with pytest.raises(ValueError, match="实际入口或调用方"):
        check(entry_paths=("lost.md",))
    with pytest.raises(TaskConflictError, match="版本"):
        check(baseline_commit="0" * 40)
    with monkeypatch.context() as other, pytest.raises(PermissionError):
        other.setenv("CODEX_THREAD_ID", _OTHER)
        check()
    with monkeypatch.context() as disabled, pytest.raises(PermissionError, match="写入"):
        _disable_writes(disabled)
        preflight_pilot_development(handoff=handoff, direct=True)
    with lock_task_store() as db:
        assert tuple(db.iterdump()) == before
    with workspace_write(developer_project, _OTHER), pytest.raises(WorkspaceBusyError):
        check()
    with pytest.raises(PermissionError, match="复核"):
        _claim()
    log_text = (tmp_path / "llm.jsonl").read_text("utf-8")
    rows = [json.loads(line) for line in log_text.splitlines()]
    assert [(row["request_id"], row["event"]) for row in rows] == [
        (_TASK_ID, f"pilot.launch.{reason}.blocked")
        for reason in ("paths", "paths", "baseline", "permission", "workspace")
    ]
    assert all(text not in log_text for text in ("planned.md", "lost.md", handoff.goal, _OTHER))


@pytest.mark.parametrize("direct", [True, False])
def test_frozen_effort_drift_blocks_only_required_roles_outside_write_transaction(
    developer_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, direct: bool
) -> None:
    decision = _approve()
    _freeze_roles("pilot_manager", "pilot_developer", "pilot_tester", "pilot_reviewer")
    calls: set[str] = set()
    unavailable = "pilot_reviewer" if direct else "pilot_developer"

    def options(role: str) -> tuple[str, tuple[str, ...]]:
        with closing(sqlite3.connect(tmp_path / "tasks.sqlite3", timeout=0)) as probe:
            probe.execute("BEGIN IMMEDIATE")
            probe.rollback()
        calls.add(role)
        return "gpt-test", () if role == unavailable else ("high",)

    monkeypatch.setattr(codex_catalog, "agent_effort_options", options)
    with pytest.raises(ValueError, match=unavailable):
        preflight_pilot_development(handoff=_handoff(), direct=direct)

    def start() -> None:
        if direct:
            _direct(decision, _handoff())
        else:
            _claim(decision)

    with pytest.raises(ValueError, match=unavailable):
        start()
    with lock_task_store() as db:
        assert db.execute("SELECT state FROM pilot_developer_runs").fetchone() == ("approved",)
        assert not db.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='pilot_acceptance'"
        ).fetchone()
    with workspace_write(developer_project, _OTHER):
        pass
    unavailable = "pilot_manager"
    start()
    assert calls == {"pilot_tester", "pilot_reviewer"} | (set() if direct else {"pilot_developer"})
    with lock_task_store() as db:
        task, criteria = db.execute("SELECT task_id, criteria FROM pilot_acceptance").fetchone()
        assert task == _TASK_ID and len(json.loads(criteria)) == 1
        assert "检查已授权文档" not in criteria
    rows = (tmp_path / "llm.jsonl").read_text("utf-8").splitlines()
    assert [json.loads(row)["event"] for row in rows[:2]] == ["pilot.launch.settings.blocked"] * 2


def test_launch_rechecks_frozen_tester_and_preserves_claim_on_model_drift(
    developer_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _freeze_roles("pilot_tester")
    model = "gpt-test"
    monkeypatch.setattr(codex_catalog, "agent_effort_options", lambda role: (model, ("high",)))
    run = _claim(_approve())
    model = "gpt-other"
    with pytest.raises(ValueError, match="pilot_tester"):
        verify_pilot_developer_launch(run=run, authorized=True)
    with pytest.raises(ValueError, match="pilot_tester"):
        record_pilot_developer_stage(run=run, status="started")
    with pytest.raises(WorkspaceBusyError), workspace_write(developer_project, _OTHER):
        pytest.fail("启动检查受阻不能释放占用")
    model = "gpt-test"
    assert verify_pilot_developer_launch(run=run, authorized=True) == (_PATH,)
    record_pilot_developer_stage(run=run, status="started")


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
    with pytest.raises(WorkspaceBusyError):
        _direct(decision, _handoff())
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
    (developer_project / _PATH).write_text("staged-only version", encoding="utf-8")
    _git(developer_project, "add", "--", _PATH)
    (developer_project / _PATH).write_text("after", encoding="utf-8")
    before_index = (developer_project / ".git/index").read_bytes()
    tester = _claim_test(run)
    record_pilot_tester_stage(run=tester, status="started")
    _pass_test(tester)
    assert (developer_project / ".git/index").read_bytes() == before_index
    snapshot = find_pilot_tester_run(task_id=_TASK_ID)
    assert snapshot is not None and snapshot.state == "passed" and snapshot.results == _checks()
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
        (_TASK_ID, f"pilot.{stage}")
        for stage in (
            "developer.claimed",
            "launch.workspace.blocked",
            "developer.started",
            "developer.ready",
            "tester.claimed",
            "tester.started",
            "tester.passed",
            "developer.completed",
        )
    ]
    assert run.call_id not in log_text
    assert tester.call_id not in log_text and tester.candidate_tree not in log_text
    assert "模拟回执原文" not in log_text


def test_tester_requires_same_ready_developer_and_checks_candidate_scope(
    developer_project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _claim(_approve())
    with pytest.raises(TaskConflictError, match="待验收"):
        _claim_test(run)
    record_pilot_developer_stage(run=run, status="started")
    with pytest.raises(TaskConflictError, match="待验收"):
        _claim_test(run)
    _status(run, "ready")
    with pytest.raises(TaskConflictError, match="待验收"):
        _claim_test(run.model_copy(update={"call_id": _OTHER}))
    with monkeypatch.context() as env:
        env.setenv("CODEX_THREAD_ID", _OTHER)
        with pytest.raises(PermissionError, match="归属"):
            _claim_test(run)
    with pytest.raises(ValueError, match="范围"):
        _claim_test(run)
    (developer_project / _PATH).write_text("approved", encoding="utf-8")
    _git(developer_project, "add", "--", _PATH)
    (developer_project / _PATH).write_text("before", encoding="utf-8")
    with pytest.raises(ValueError, match="候选树与开发回执"):
        _claim_test(run)
    _git(developer_project, "restore", "--staged", "--", _PATH)
    (developer_project / _PATH).write_text("approved", encoding="utf-8")
    unrelated = developer_project / "other.md"
    unrelated.write_text("outside approval", encoding="utf-8")
    with pytest.raises(ValueError, match="范围"):
        _claim_test(run)
    _git(developer_project, "add", "--", unrelated.name)
    unrelated.unlink()
    with pytest.raises(ValueError, match="范围"):
        _claim_test(run)
    _git(developer_project, "restore", "--staged", "--", unrelated.name)
    tester = _claim_test(run)
    with pytest.raises(TaskConflictError, match="已认领"):
        _claim_test(run)
    claimed = find_pilot_tester_run(task_id=run.task_id)
    assert claimed is not None and claimed.run == tester
    with pytest.raises(TaskConflictError, match="测试"):
        _status(run, "failed")
    with pytest.raises(WorkspaceBusyError), workspace_write(developer_project, _OTHER):
        pytest.fail("测试认领与原开发任务共用工作区占用")
    assert release_stopped_workspace(developer_project, _TASK_ID)
    snapshot = find_pilot_tester_run(task_id=_TASK_ID)
    assert snapshot is not None and snapshot.state == "interrupted"
    with workspace_write(developer_project, _OTHER):
        pass


def test_tester_cannot_pass_without_exact_started_verified_checks(developer_project: Path) -> None:
    developer = _ready_test_worktree(developer_project)
    run = _claim_test(developer)
    with pytest.raises(TaskConflictError, match="阶段"):
        _pass_test(run)
    record_pilot_tester_stage(run=run, status="started")
    for updates in (
        {"task_id": _OTHER},
        {"call_id": _OTHER},
        {"developer_call_id": _OTHER},
        {"candidate_tree": "c" * 40},
        {"results": [{"check_id": "python", "outcome": "passed"}]},
        {"results": [{"check_id": "outside", "outcome": "passed"}]},
        {"results": [item.model_dump() for item in _checks(outcome="failed")]},
        {"results": [item.model_dump() for item in _checks(outcome="unverified")]},
    ):
        with pytest.raises(ValueError):
            record_pilot_tester_stage(
                run=run,
                status="passed",
                execution_stopped=True,
                report_origin_verified=True,
                report=_test_report(run, **updates),
                verified_results=_checks(),
            )
    with pytest.raises(ValueError, match="回执"):
        record_pilot_tester_stage(run=run, status="passed", execution_stopped=True)
    with pytest.raises(ValueError, match="来源"):
        record_pilot_tester_stage(
            run=run,
            status="passed",
            execution_stopped=True,
            report=_test_report(run),
            verified_results=_checks(),
        )
    with pytest.raises(ValueError, match="逐项"):
        record_pilot_tester_stage(
            run=run,
            status="passed",
            execution_stopped=True,
            report=_test_report(run),
            report_origin_verified=True,
            verified_results=_checks(outcome="unverified"),
        )
    failed = _checks(outcome="failed")
    record_pilot_tester_stage(
        run=run,
        status="failed",
        execution_stopped=True,
        report_origin_verified=True,
        report=_test_report(run, status="failed", results=[item.model_dump() for item in failed]),
        verified_results=failed,
    )
    snapshot = find_pilot_tester_run(task_id=_TASK_ID)
    assert snapshot is not None and snapshot.state == "failed" and snapshot.results == failed
    commit = _commit_file(developer_project, _PATH, "candidate")
    with pytest.raises(ValueError, match="独立测试"):
        _complete(developer, commit)


def test_tester_rechecks_changed_content_at_start_pass_and_delivery(
    developer_project: Path,
) -> None:
    developer = _ready_test_worktree(developer_project)
    run = _claim_test(developer)
    file = developer_project / _PATH
    file.write_text("different", encoding="utf-8")
    with pytest.raises(ValueError, match="候选内容"):
        record_pilot_tester_stage(run=run, status="started")
    file.write_text("candidate", encoding="utf-8")
    record_pilot_tester_stage(run=run, status="started")
    file.write_text("different", encoding="utf-8")
    with pytest.raises(ValueError, match="候选内容"):
        _pass_test(run)
    file.write_text("candidate", encoding="utf-8")
    _pass_test(run)
    wrong = _commit_file(developer_project, _PATH, "unverified version")
    with pytest.raises(ValueError, match="候选树"):
        _complete(developer, wrong)


@pytest.mark.parametrize("opt_in", [False, True])
def test_new_developer_requires_tester_while_legacy_ready_can_opt_in(
    developer_project: Path,
    *,
    opt_in: bool,
) -> None:
    base = _git(developer_project, "rev-parse", "HEAD")
    developer = _ready_test_worktree(developer_project)
    commit = _commit_file(developer_project, _PATH, "candidate")
    with pytest.raises(ValueError, match="同号原生独立测试"):
        _complete(developer, commit)
    with lock_task_store() as db:
        db.execute("DELETE FROM pilot_tester_runs WHERE task_id=?", (_TASK_ID,))
    with pytest.raises(TaskConflictError, match="缺少独测"):
        _complete(developer, commit)
    # A legacy ready row predates both the tester requirement and the acceptance digest.
    with lock_task_store() as db, db:
        db.execute("DELETE FROM pilot_acceptance WHERE task_id=?", (_TASK_ID,))
        db.execute(
            "UPDATE pilot_developer_runs SET acceptance_digest=NULL WHERE task_id=?", (_TASK_ID,)
        )
    if opt_in:
        _git(developer_project, "reset", "--mixed", base)
        tester = _claim_test(developer)
        record_pilot_tester_stage(run=tester, status="started")
        _pass_test(tester)
        commit = _commit_file(developer_project, _PATH, "candidate")
    _complete(developer, commit)


def test_tester_can_bind_deleted_and_untracked_files_and_record_blocked(
    developer_project: Path,
) -> None:
    run = claim_pilot_developer(
        decision=_approve(),
        manager_report=_MANAGER,
        authorized=True,
        role_available=True,
        allowed_paths=(_PATH, "replacement.md"),
        handoff=_handoff((_PATH, "replacement.md")),
    )
    record_pilot_developer_stage(run=run, status="started")
    (developer_project / _PATH).unlink()
    (developer_project / "replacement.md").write_text("new", encoding="utf-8")
    record_pilot_developer_stage(
        run=run,
        status="ready",
        execution_stopped=True,
        report=_receipt(run, changed_paths=[_PATH, "replacement.md"]),
    )
    tester = _claim_test(run)
    record_pilot_tester_stage(run=tester, status="started")
    checks = _checks(outcome="unverified")
    record_pilot_tester_stage(
        run=tester,
        status="blocked",
        execution_stopped=True,
        report_origin_verified=True,
        report=_test_report(
            tester, status="blocked", results=[item.model_dump() for item in checks]
        ),
        verified_results=checks,
    )
    snapshot = find_pilot_tester_run(task_id=_TASK_ID)
    assert snapshot is not None and snapshot.state == "blocked" and snapshot.results == checks
    _git(developer_project, "add", "-A")
    _git(developer_project, "commit", "-m", "fixture")
    with pytest.raises(ValueError, match="独立测试"):
        _complete(run, _git(developer_project, "rev-parse", "HEAD"))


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


def test_developer_launch_requires_live_owner_call_and_write_authorization(
    developer_project: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run = _claim(_approve())
    with pytest.raises(PermissionError, match="授权"):
        verify_pilot_developer_launch(run=run, authorized=False)
    with monkeypatch.context() as other:
        other.setenv("CODEX_THREAD_ID", _OTHER)
        with pytest.raises(PermissionError, match="归属"):
            verify_pilot_developer_launch(run=run, authorized=True)
    with pytest.raises(TaskConflictError, match="原调用"):
        verify_pilot_developer_launch(
            run=run.model_copy(update={"call_id": _OTHER}), authorized=True
        )
    with monkeypatch.context() as off:
        _disable_writes(off)
        with pytest.raises(PermissionError, match="写入"):
            verify_pilot_developer_launch(run=run, authorized=True)
        with pytest.raises(PermissionError, match="写入"):
            record_pilot_developer_stage(run=run, status="started")
    rows = (tmp_path / "llm.jsonl").read_text("utf-8").splitlines()
    assert [json.loads(row)["event"] for row in rows] == [
        "pilot.developer.claimed",
        *(["pilot.launch.permission.blocked"] * 3),
    ]
    assert verify_pilot_developer_launch(run=run, authorized=True) == (_PATH,)
    record_pilot_developer_stage(run=run, status="started")
    with pytest.raises(TaskConflictError, match="阶段"):
        verify_pilot_developer_launch(run=run, authorized=True)


@pytest.mark.parametrize("drift", ("head", "path", "lease"))
def test_developer_launch_and_started_reject_drift_after_claim(
    developer_project: Path, drift: str
) -> None:
    run = _claim(_approve())
    assert verify_pilot_developer_launch(run=run, authorized=True) == (_PATH,)
    error: type[Exception]
    if drift == "head":
        _commit_file(developer_project, _PATH, "different revision")
        error, match = TaskConflictError, "版本"
    elif drift == "path":
        approved_file = developer_project / _PATH
        approved_file.unlink()
        approved_file.mkdir()
        error, match = ValueError, "普通文件"
    else:
        with lock_task_store() as db:
            db.execute(
                "UPDATE workspace_writers SET request_id=? WHERE request_id=?",
                (_OTHER, run.task_id),
            )
        error, match = TaskConflictError, "工作区占用"

    with pytest.raises(error, match=match):
        verify_pilot_developer_launch(run=run, authorized=True)
    with pytest.raises(error, match=match):
        record_pilot_developer_stage(run=run, status="started")
    with lock_task_store() as db:
        stage = db.execute(
            "SELECT state FROM pilot_developer_runs WHERE task_id=? AND call_id=?",
            (run.task_id, run.call_id),
        ).fetchone()
        writer = db.execute("SELECT request_id FROM workspace_writers").fetchone()
    assert stage == ("claimed",)
    assert writer == (_OTHER if drift == "lease" else run.task_id,)


@pytest.mark.parametrize("drift", ("entry_missing", "caller_directory", "caller_link"))
def test_first_developer_rechecks_entry_and_caller_outside_write_scope(
    developer_project: Path, drift: str
) -> None:
    _commit_file(developer_project, "entry.py", "entry")
    head = _commit_file(developer_project, "caller.py", "caller")
    handoff = _handoff().model_copy(
        update={"entry_paths": ("entry.py",), "caller_paths": ("caller.py",)}
    )
    run = _claim(_approve(), handoff=handoff)
    assert verify_pilot_developer_launch(run=run, authorized=True) == (_PATH,)

    target = developer_project / ("entry.py" if drift == "entry_missing" else "caller.py")
    target.unlink()
    if drift == "caller_directory":
        target.mkdir()
    elif drift == "caller_link":
        external_reference = developer_project.parent / "link-target.py"
        external_reference.write_text("replacement", encoding="utf-8")
        os.link(external_reference, target)

    assert _current_commit() == head
    with pytest.raises(ValueError, match="实际入口或调用方"):
        verify_pilot_developer_launch(run=run, authorized=True)
    with pytest.raises(ValueError, match="实际入口或调用方"):
        record_pilot_developer_stage(run=run, status="started")
    with lock_task_store() as db:
        assert db.execute("SELECT state FROM pilot_developer_runs").fetchone() == ("claimed",)
        assert db.execute("SELECT request_id FROM workspace_writers").fetchone() == (run.task_id,)
        assert db.execute(
            "SELECT call_id, entry_paths, caller_paths FROM pilot_developer_handoffs"
        ).fetchone() == (run.call_id, '["entry.py"]', '["caller.py"]')

    if drift == "caller_directory":
        target.rmdir()
    elif drift == "caller_link":
        target.unlink()
    target.write_text("restored", encoding="utf-8")
    record_pilot_developer_stage(run=run, status="started")


def test_older_developer_claim_can_start_without_handoff_table(developer_project: Path) -> None:
    _commit_file(developer_project, "entry.py", "entry")
    handoff = _handoff().model_copy(update={"entry_paths": ("entry.py",)})
    run = _claim(_approve(), handoff=handoff)
    with lock_task_store() as db:
        db.execute("DROP TABLE pilot_developer_handoffs")
        db.execute("DROP TABLE pilot_agent_settings")
    (developer_project / "entry.py").unlink()
    assert verify_pilot_developer_launch(run=run, authorized=True) == (_PATH,)
    record_pilot_developer_stage(run=run, status="started")


def test_repair_can_start_after_original_entry_removed_within_scope(
    developer_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _freeze_roles("pilot_reviewer")
    efforts = ("high",)
    monkeypatch.setattr(codex_catalog, "agent_effort_options", lambda role: ("gpt-test", efforts))
    (developer_project / ".git/info/exclude").write_text("/output/temp/*\n", encoding="utf-8")
    first = _claim(_approve())
    record_pilot_developer_stage(run=first, status="started")
    (developer_project / _PATH).unlink()
    _status(first, "ready")
    test = _claim_test(first)
    approved = (
        PilotApprovedCheck(_CHECKS[0], "frontend_tests"),
        PilotApprovedCheck(_CHECKS[1], "frontend_types"),
    )
    with open_pilot_test_checks(test, approved):
        pass
    record_pilot_tester_stage(run=test, status="started")
    failed = _checks(outcome="failed")
    record_pilot_tester_stage(
        run=test,
        status="failed",
        report=_test_report(
            test, status="failed", results=[result.model_dump() for result in failed]
        ),
        execution_stopped=True,
        report_origin_verified=True,
        verified_results=failed,
    )
    decision = PilotDecision(task_id=first.task_id, action="repair", reason="模拟受控返修")
    with patch("workbench.workflow.entry._invoke_pilot", return_value=decision):
        review_pilot_test_failure(
            test_run=test, diagnosis="模拟入口缺失缺陷", execution_stopped=True, authorized=True
        )
    efforts = ("low",)
    with pytest.raises(ValueError, match="pilot_reviewer"):
        claim_pilot_repair(test_run=test, decision=decision, authorized=True, role_available=True)
    assert find_pilot_developer_run(task_id=first.task_id) == first
    previous = find_pilot_tester_run(task_id=first.task_id)
    assert previous and previous.run == test and previous.state == "failed"
    efforts = ("high",)
    repair = claim_pilot_repair(
        test_run=test, decision=decision, authorized=True, role_available=True
    )

    assert repair.call_id != first.call_id
    assert verify_pilot_developer_launch(run=repair, authorized=True) == (_PATH,)
    record_pilot_developer_stage(run=repair, status="started")
    with lock_task_store() as db:
        assert db.execute("SELECT call_id FROM pilot_developer_handoffs").fetchone() == (
            first.call_id,
        )


@pytest.mark.parametrize("direct", [False, True])
def test_initial_gate_rejects_reference_lost_before_reservation(
    developer_project: Path, monkeypatch: pytest.MonkeyPatch, direct: bool
) -> None:
    _commit_file(developer_project, "caller.py", "caller")
    handoff = _handoff().model_copy(update={"caller_paths": ("caller.py",)})
    decision = _approve()
    verify_head = pilot_developer._verify_handoff_head

    def lose_caller(baseline: str) -> None:
        verify_head(baseline)
        (developer_project / "caller.py").unlink()

    with monkeypatch.context() as timing:
        timing.setattr(pilot_developer, "_verify_handoff_head", lose_caller)
        with pytest.raises(ValueError, match="实际入口或调用方"):
            if direct:
                _direct(decision, handoff)
            else:
                _claim(decision, handoff=handoff)
    assert find_pilot_developer_run(task_id=_TASK_ID) is None
    with lock_task_store() as db:
        assert db.execute("SELECT state FROM pilot_developer_runs").fetchone() == ("approved",)
        assert (
            db.execute(
                "SELECT 1 FROM sqlite_schema WHERE name='pilot_developer_handoffs'"
            ).fetchone()
            is None
        )
    with workspace_write(developer_project, _OTHER):
        pass


def test_developer_cannot_claim_after_original_direct_route(developer_project: Path) -> None:
    decision = _approve()
    _direct(decision, _handoff())
    with pytest.raises(TaskConflictError, match="接手"):
        _claim(decision)


def test_forged_direct_route_and_invalid_handoff_leave_no_claim(
    developer_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(TaskConflictError, match="复核"):
        _direct(_FINISH, _handoff())
    decision = _approve()

    def attempt(handoff: PilotDevelopmentHandoff | None = None) -> PilotDeveloperRun:
        return claim_pilot_developer(
            decision=decision,
            manager_report=_MANAGER,
            authorized=True,
            role_available=True,
            allowed_paths=(_PATH,),
            handoff=handoff,
        )

    with pytest.raises(ValueError, match="交接"):
        attempt()
    with pytest.raises(ValueError, match="验收"):
        attempt(_handoff().model_copy(update={"acceptance": ("其他验收",)}))
    with pytest.raises(ValueError, match="入口"):
        attempt(_handoff().model_copy(update={"entry_paths": ("missing.md",)}))
    with pytest.raises(PermissionError, match="范围"):
        attempt(_handoff(("another.md",)))
    with pytest.raises(TaskConflictError, match="版本"):
        attempt(_handoff().model_copy(update={"baseline_commit": "f" * 40}))
    with pytest.raises(TaskConflictError, match="复核"):
        _direct(decision.model_copy(update={"reason": "伪造复核"}), _handoff())
    with monkeypatch.context() as off:
        _disable_writes(off)
        with pytest.raises(PermissionError, match="写入"):
            _direct(decision, _handoff())
        with pytest.raises(PermissionError, match="写入"):
            attempt(_handoff())
    assert find_pilot_developer_run(task_id=_TASK_ID) is None
    with workspace_write(developer_project, _OTHER), pytest.raises(WorkspaceBusyError):
        _direct(decision, _handoff())
    assert _claim(decision).task_id == _TASK_ID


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
from workbench.workflow.entry import PilotDevelopmentHandoff, claim_pilot_developer
from workbench.workflow.pilot_developer import _current_commit
from workbench.workflow.task_store import TaskConflictError

directory, root = map(Path, sys.argv[1:3])
decision = PilotDecision.model_validate_json(sys.argv[3])
with (
    patch("workbench.workflow.task_store._get_task_path", return_value=directory / "tasks.sqlite3"),
    patch("workbench.workflow.pilot_developer._ROOT", root),
    patch("backend.config._development", DevelopmentSettings(
        enabled=True, allow_writes=True, logging=DevelopmentLogSettings(directory=directory)
    )),
):
    if sys.stdin.read() != "go":
        raise SystemExit(4)
    try:
        run = claim_pilot_developer(
            decision=decision, manager_report=sys.argv[4],
            authorized=True, role_available=True, allowed_paths=("README.md",),
            handoff=PilotDevelopmentHandoff(
                task_id=decision.task_id, baseline_commit=_current_commit(), goal="fixture",
                scope="documentation", acceptance=("检查已授权文档",), entry_paths=("README.md",),
                caller_paths=("README.md",), allowed_paths=("README.md",),
            ),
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
