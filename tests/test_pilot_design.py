"""开工前的独立场景设计只允许一次真实归属的只读调用。"""

import json
import subprocess
import tomllib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from test_pilot_developer import (
    _DISPATCH,
    _FINISH,
    _MANAGER,
    _OTHER,
    _OWNER,
    _TASK_ID,
    _approve,
    _claim,
    _freeze_roles,
)
from test_pilot_developer import developer_project as developer_project
from test_pilot_native_run import _bind, _finish, _item, _notice, _reply

from backend.config import get_development_settings
from workbench.agents.pilot import PilotDecision
from workbench.agents.pilot_scenarios import PilotScenarioDesign
from workbench.logger.llm_log import PILOT_ROLE_SETTINGS_EVENT
from workbench.models import codex_catalog
from workbench.workflow import pilot_native_run as native
from workbench.workflow.entry import review_pilot_manager
from workbench.workflow.pilot_design import (
    DESIGN_MESSAGE,
    PilotDesignRun,
    design_pilot_scenarios,
    find_pilot_design,
    verify_design,
)
from workbench.workflow.task_store import TaskConflictError, lock_task_store, table_exists

_CASE = {
    "criterion": "A1",
    "kind": "failure",
    "when": "模拟文档缺失",
    "action": "读取指定文档",
    "expected": "显示缺失提示",
}


def _design(manager: str = _MANAGER, decision: PilotDecision = _FINISH) -> PilotScenarioDesign:
    return design_pilot_scenarios(decision=decision, manager_report=manager, authorized=True)


def _receipt(run: PilotDesignRun, **changes: object) -> str:
    return json.dumps(
        {"task_id": run.task_id, "call_id": run.call_id, "cases": [_CASE]} | changes,
        ensure_ascii=False,
    )


def _state() -> str:
    snapshot = find_pilot_design(task_id=_TASK_ID)
    assert snapshot is not None
    with lock_task_store() as db:
        call_id, state, digest = db.execute(
            "SELECT call_id, state, digest FROM pilot_scenario_designs"
        ).fetchone()
        assert (digest is not None) == (state == "signed")
        assert snapshot.model_dump() == {"task_id": _TASK_ID, "call_id": call_id, "state": state}
        return snapshot.state


@pytest.mark.parametrize(
    "mode",
    ["default", "explicit", "wrong_effort", "wrong_role", "template", "shell", "tool", "writable"],
)
def test_design_requires_read_only_child_and_tester_settings(
    developer_project: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    _approve()
    if mode != "default":
        _freeze_roles("pilot_tester")
    monkeypatch.setattr(codex_catalog, "agent_effort_options", lambda _: ("gpt-test", ("high",)))
    monkeypatch.setattr(native, "build_child_environment", dict)
    monkeypatch.setattr(native, "resolve_codex_cli", lambda _: "fake-codex")
    monkeypatch.setattr(native, "_pilot_mcp_overrides", lambda *args: [])
    overrides: list[Path] = []

    def open_process(args: list[str], **options: Any) -> nullcontext[SimpleNamespace]:
        assert _state() == "dispatched"
        disabled = {args[i + 1] for i, value in enumerate(args) if value == "--disable"}
        assert {"shell_tool", "view_image", "apps", "plugins", "memories"} <= disabled
        prefix = "agents.pilot_tester.config_file="
        (config,) = [arg for arg in args if arg.startswith(prefix)]
        source = Path(json.loads(config[len(prefix) :]))
        overrides.append(source)
        template = tomllib.loads(source.read_text("utf-8"))
        assert template["features"]["shell_tool"] is False
        assert not any(template["features"].values())
        assert "pilot_test_checks" not in template["developer_instructions"]
        assert "只设计异常场景" in template["developer_instructions"]
        assert template.get("model_reasoning_effort") == (None if mode == "default" else "high")
        return nullcontext(SimpleNamespace(poll=lambda: 0))

    def exchange(child: Any, session: native._Session, timeout: float) -> None:
        assert session.role == "pilot_tester" and session.profile == ":read-only"
        assert session.expected_role_file == overrides[-1]
        assert "更正已授权文档" not in session.message
        assert "模拟规划通过" not in session.message
        context = json.loads(session.message.splitlines()[1])
        assert context == {
            "task_id": _TASK_ID,
            "call_id": context["call_id"],
            "summary": "模拟目标",
            "acceptance": {"A1": "检查已授权文档"},
        }
        _reply(session, 1)
        _reply(
            session,
            2,
            config={
                "features": {"shell_tool": mode == "shell"},
                "agents": {
                    "pilot_tester": {
                        "config_file": "ordinary.toml" if mode == "template" else str(overrides[-1])
                    }
                },
            },
        )
        _reply(
            session,
            3,
            thread={"id": "root", "ephemeral": True},
            cwd=str(native._ROOT),
            runtimeWorkspaceRoots=[str(native._ROOT)],
            approvalPolicy="never",
            activePermissionProfile={"id": ":read-only"},
            sandbox={"type": "workspaceWrite" if mode == "writable" else "readOnly"},
            model="gpt-test",
        )
        _notice(session, "turn/started", threadId="root", turn={"id": "root-turn"})
        _reply(session, 4, turn={"id": "root-turn"})
        _notice(
            session,
            "turn/started",
            threadId="child",
            turn={"id": "child-turn", "rootTurnId": "root-turn"},
        )
        _bind(
            session,
            role="pilot_developer" if mode == "wrong_role" else "pilot_tester",
            model="gpt-test",
            effort="low" if mode == "wrong_effort" else "high",
        )
        if mode == "tool":
            _item(session, "item/started", id="tool", type="commandExecution")
        if session.error:
            raise session.error
        assert _state() == "started"
        _item(
            session,
            "item/completed",
            id="report",
            type="agentMessage",
            phase="final_answer",
            text=json.dumps({"task_id": _TASK_ID, "call_id": context["call_id"], "cases": [_CASE]}),
        )
        _finish(session)

    monkeypatch.setattr(subprocess, "Popen", open_process)
    monkeypatch.setattr(native, "_exchange", exchange)
    if mode in ("default", "explicit"):
        design = _design()
        assert _state() == "signed"
        if mode == "explicit":
            logs = (developer_project.parent / "llm.jsonl").read_text("utf-8").splitlines()
            (event,) = map(json.loads, logs)
            assert event["event"] == PILOT_ROLE_SETTINGS_EVENT
            assert event["request_id"] == _TASK_ID and event["settings_role"] == "pilot_tester"
            assert event["settings_revision"] == 0 and event["settings_effort"] == "high"
        with lock_task_store() as db:
            verify_design(db, design)
            for changed in (
                {"call_id": _OTHER},
                {"task_id": _OTHER},
                {"cases": (design.cases[0].model_copy(update={"expected": "篡改"}),)},
            ):
                with pytest.raises(TaskConflictError):
                    verify_design(db, design.model_copy(update=changed))
        with pytest.raises(TaskConflictError, match="重复派发"):
            _design()
        monkeypatch.setenv("CODEX_THREAD_ID", _OTHER)
        assert find_pilot_design(task_id=_TASK_ID) is None
        for pattern in ("tasks.sqlite3*", "*.jsonl"):
            for path in developer_project.parent.glob(pattern):
                assert all(
                    text.encode() not in path.read_bytes() for text in ("模拟目标", _CASE["when"])
                )
    else:
        with pytest.raises(native.PilotNativeRunError):
            _design()
        assert _state() == ("started" if mode == "tool" else "dispatched")
    assert len(overrides) == 1 and not overrides[0].exists()


def test_before_design_requires_original_approval_and_host(
    developer_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with patch.object(native, "run_pilot_native_role") as call:
        assert find_pilot_design(task_id=_TASK_ID) is None
        with pytest.raises(PermissionError):
            _design()
        _approve()
        with pytest.raises(PermissionError):
            design_pilot_scenarios(decision=_FINISH, manager_report=_MANAGER, authorized=False)
        with pytest.raises(ValueError):
            _design(decision=_DISPATCH)
        with pytest.raises(PermissionError):
            _design(decision=_FINISH.model_copy(update={"reason": "擅改"}))
        with pytest.raises(PermissionError):
            _design(json.dumps(json.loads(_MANAGER) | {"steps": ["更换步骤"]}))
        with pytest.raises(ValueError):
            _design(_MANAGER.replace(_TASK_ID, _OTHER))
        with pytest.raises(ValueError):
            _design('{"status":"blocked",' + _MANAGER[1:])
        monkeypatch.setenv("CODEX_THREAD_ID", _OTHER)
        with pytest.raises(PermissionError):
            _design()
        monkeypatch.setenv("CODEX_THREAD_ID", _OWNER)
        monkeypatch.setenv("JOBPILOT_CODEX_CHILD", "1")
        with pytest.raises(RuntimeError):
            _design()
        with pytest.raises(RuntimeError):
            find_pilot_design(task_id=_TASK_ID)
        monkeypatch.delenv("JOBPILOT_CODEX_CHILD")
        settings = get_development_settings()
        with monkeypatch.context() as local:
            local.setattr(
                "backend.config._development", settings.model_copy(update={"enabled": False})
            )
            with pytest.raises(PermissionError):
                _design()
        _claim()
        with pytest.raises(PermissionError):
            _design()
        call.assert_not_called()
    with lock_task_store() as db:
        assert not table_exists(db, "pilot_scenario_designs")


@pytest.mark.parametrize(
    "error",
    ["task", "call", "outside", "normal", "empty", "extra", "duplicate", "truncated", "missing"],
)
def test_invalid_or_incomplete_design_cannot_be_signed_or_resent(
    developer_project: Path, error: str
) -> None:
    manager = _MANAGER
    if error == "missing":
        manager = json.dumps(json.loads(_MANAGER) | {"acceptance": ["第一项", "第二项"]})
    with patch("workbench.workflow.entry._invoke_pilot", return_value=_FINISH):
        review_pilot_manager("模拟", dispatch=_DISPATCH, report=manager)

    def invalid(
        task_id: str, *, run: PilotDesignRun, on_started: Callable[[], None], **kwargs: Any
    ) -> str:
        native._approved_context(task_id, "design", run, None)
        on_started()
        return {
            "task": _receipt(run, task_id=_OTHER),
            "call": _receipt(run, call_id=_OTHER),
            "outside": _receipt(run, cases=[_CASE, _CASE | {"criterion": "A2", "when": "额外"}]),
            "normal": _receipt(run, cases=[_CASE | {"kind": "normal"}]),
            "empty": _receipt(run, cases=[]),
            "extra": _receipt(run, cases=[_CASE | {"check_id": "unauthorized"}]),
            "duplicate": _receipt(run).replace('"kind":', '"kind":"boundary","kind":'),
            "truncated": _receipt(run)[:-1],
            "missing": _receipt(run),
        }[error]

    with patch.object(native, "run_pilot_native_role", side_effect=invalid) as call:
        with pytest.raises(ValueError, match="场景设计回执") as rejected:
            _design(manager)
        assert _CASE["when"] not in str(rejected.value)
        assert _state() == "invalid"
        with pytest.raises(TaskConflictError):
            _design(manager)
        call.assert_called_once()


@pytest.mark.parametrize("mode", ["no_callback", "unknown", "drift"])
def test_design_requires_start_and_unchanged_approval(developer_project: Path, mode: str) -> None:
    _approve()

    def incomplete(
        task_id: str, *, run: PilotDesignRun, on_started: Callable[[], None], **kwargs: Any
    ) -> str:
        native._approved_context(task_id, "design", run, None)
        if mode != "no_callback":
            on_started()
            if mode == "unknown":
                raise native.PilotNativeRunError("未确认退出")
            with lock_task_store() as db:
                db.execute("UPDATE pilot_developer_runs SET state='claimed'")
        return _receipt(run)

    with patch.object(native, "run_pilot_native_role", side_effect=incomplete) as call:
        with pytest.raises(
            {
                "no_callback": TaskConflictError,
                "unknown": native.PilotNativeRunError,
                "drift": PermissionError,
            }[mode]
        ):
            _design()
        assert _state() == ("dispatched" if mode == "no_callback" else "started")
        with pytest.raises((TaskConflictError, PermissionError)):
            _design()
        call.assert_called_once()


def test_both_design_claim_and_native_dispatch_are_unique(developer_project: Path) -> None:
    _approve()
    low_level = native.run_pilot_native_role

    def launch(
        task_id: str, *, run: PilotDesignRun, on_started: Callable[[], None], **kwargs: Any
    ) -> str:
        assert _state() == "claimed"
        for overrides in (
            {"stage": "tester"},
            {"full_access_authorized": True},
            {"permission_profile": ":danger-full-access", "full_access_authorized": True},
            {"message": "擅自追加材料"},
        ):
            with pytest.raises((PermissionError, ValueError)):
                low_level(task_id, run=run, on_started=on_started, **(kwargs | overrides))
        assert kwargs["stage"] == "design" and kwargs["message"] == DESIGN_MESSAGE
        race = Barrier(2, timeout=10)

        def consume() -> bool:
            race.wait()
            try:
                native._approved_context(task_id, "design", run, None)
                return True
            except TaskConflictError:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(lambda _: consume(), range(2))) == [False, True]
        on_started()
        with pytest.raises(TaskConflictError):
            low_level(task_id, run=run, on_started=on_started, **kwargs)
        return _receipt(run)

    start = Barrier(2, timeout=10)

    def compete() -> bool:
        start.wait()
        try:
            _design()
            return True
        except TaskConflictError:
            return False

    with (
        patch.object(native, "run_pilot_native_role", side_effect=launch) as call,
        patch.object(native, "resolve_codex_cli", side_effect=AssertionError),
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        assert sorted(pool.map(lambda _: compete(), range(2))) == [False, True]
        call.assert_called_once()
    assert _state() == "signed"
