"""模拟 App Server 收包和已校验的沙箱回执，不启动模型、CLI 或检查子进程。"""

import json
import subprocess
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from threading import Barrier
from typing import Any
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from test_development import (
    _AUDIT,
    _BACKEND_TASK,
    _CASES,
    _DOCUMENT,
    _PASSED,
    _assert_permissions,
    _completed,
    _decision,
    _defects,
    _development_plan,
    _plan,
    _set_replies,
    _tested,
)
from test_development import cli as cli
from test_swe_driver import _handshake, _invoke_once, _native_handshake

from backend.config import get_development_settings
from workbench.agents import Role
from workbench.agents.role_agents import invoke_role
from workbench.logger import request_context
from workbench.logger.codex_events import CodexEvents
from workbench.logger.swe_usage import TurnMeter
from workbench.models import swe_driver
from workbench.models.codex_workspace import codex_command
from workbench.models.swe_driver import _Session
from workbench.monitor.backend.monitor_api import create_app
from workbench.tools import agent_tools, check_tools
from workbench.tools.execution_evidence import (
    VerificationEvidence,
    bind_evidence,
    can_verify_frontend,
    collect_evidence,
)
from workbench.tools.tool_reply import ToolBody, decode_reply
from workbench.tools.tool_scope import ToolError
from workbench.workflow.entry import (
    ChatRequest,
    get_development_task,
    list_development_task_ids,
    resume_development,
    run_development,
)
from workbench.workflow.intent import ExecutionReport, role_dispatch
from workbench.workflow.intent.output_schema import parse_role_output
from workbench.workflow.intent.task_state import (
    MonitoringInterruptedError,
    check_verification,
    covers_frontend,
)
from workbench.workflow.intent.work_plan import IndependentTestReport, TaskBreakdown

_FILE = "tests/test_demo.py"
_NODE = _FILE + "::test_private"
_SOURCE = "backend/jobs/job_store.py"
_ROLE = Role.TEST_ENGINEER
_BACKEND = Role.BACKEND_DEVELOPER
_FRONTEND = Role.FRONTEND_DEVELOPER
_DIFF = f"git diff --check OK (1). {check_tools._SCOPE}"
_MYPY = f"{_FILE}:3 [assignment]"
_REPORT = ExecutionReport.model_validate_json(_completed("完成"))


@pytest.fixture(autouse=True)
def isolate_task_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 模拟协议仍执行宿主取消检查，不能读取桌面的真实任务库。
    monkeypatch.setattr(
        "workbench.workflow.task_store._get_task_path", lambda: tmp_path / "tasks.sqlite3"
    )


def _review(
    *calls: tuple[str, Mapping[str, object], str], root: Path | None = None
) -> VerificationEvidence:
    from workbench.tools.execution_evidence import _Turn

    turn = _Turn(root or Path.cwd(), Role.CODE_REVIEWER)
    for i, (name, arguments, text) in enumerate(calls):
        reply = agent_tools._result(text, name=name)
        turn.record(str(i), name, arguments, reply)
        turn.confirm(dict(id=str(i), status="completed", **reply))

    def recheck(queries: list[tuple[str, object]]) -> Iterator[ToolBody]:
        assert turn.review is not None
        texts = {"git_status": turn.review.status, "git_diff": _PATCH, "read_batch": "[1 ok]\ncode"}
        for tool, args in queries:
            result = (
                agent_tools._execute(root, False, tool, args)
                if root is not None
                else agent_tools._result(texts[tool], name=tool)
            )
            yield decode_reply(tool, result)

    turn.finish(recheck)
    return turn.snapshot()


_HEADER = f"[git_status]\n M {_FILE}\n[git_diff]\n"
_PATCH = f"diff --git a/{_FILE} b/{_FILE}\n@@ -1 +1 @@\n-old\n+new\n"


def test_review_requires_current_untracked_text(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    path = tmp_path / _FILE
    path.parent.mkdir()
    path.write_bytes(b"code\r\n")
    diff = ("git_diff", {"include_status": True}, _HEADER.replace(" M ", "?? "))
    read = ("read_batch", {"items": [_FILE]}, "[1 ok]\ncode\n")
    assert _review(diff, read, root=tmp_path).review_complete
    path.write_bytes(b"edit\r\n")
    assert not _review(diff, read, root=tmp_path).review_complete
    fresh = ("read_batch", {"items": [_FILE]}, "[1 ok]\nedit\n")
    assert _review(diff, read, fresh, root=tmp_path).review_complete
    path.write_bytes(b"edit")
    assert not _review(diff, fresh, root=tmp_path).review_complete
    path.write_bytes(b"edit\n")
    subprocess.run(["git", "add", "--", _FILE], cwd=tmp_path, check=True)
    assert not _review(diff, fresh, root=tmp_path).review_complete


def test_review_requires_current_tracked_diff_and_manifest(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True)

    git("init", "-q")
    path = tmp_path / _FILE
    path.parent.mkdir()
    path.write_bytes(b"x = 1\n")
    git("add", "--", _FILE)
    git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "base")
    path.write_bytes(b"x = 2\n")
    diff = (
        "git_diff",
        {"include_status": True},
        check_tools.git_diff(tmp_path, include_status=True),
    )
    assert _review(diff, root=tmp_path).review_complete
    path.write_bytes(b"x = 5\n")
    assert not _review(diff, root=tmp_path).review_complete
    path.write_bytes(b"x = 2\n")
    (tmp_path / "tests/test_other.py").write_bytes(b"code")
    assert not _review(diff, root=tmp_path).review_complete


def test_review_batch_cannot_carry_read_across_changed_manifests() -> None:
    from workbench.tools.execution_evidence import _Turn

    turn = _Turn(Path.cwd(), Role.CODE_REVIEWER)
    calls: list[tuple[str, dict[str, object], str]] = [
        ("git_status", {}, f"?? {_FILE}\n?? tests/test_other.py"),
        ("read_batch", {"items": [_FILE]}, "[1 ok]\ncode"),
        ("git_diff", {"include_status": True}, _HEADER.replace(" M ", "?? ")),
    ]
    entries = [
        (str(i), (name, args), agent_tools._result(text, name=name))
        for i, (name, args, text) in enumerate(calls)
    ]
    turn.record_batch(entries)
    for key, _, reply in entries:
        turn.confirm(dict(id=key, status="completed", **reply))
    with patch("workbench.tools.execution_evidence.log_event") as log:
        turn.finish(lambda _: pytest.fail("不得补签"))
        assert not turn.snapshot().review_complete
    log.assert_called_once_with(
        "agent.review.added", "审查缺少新增文件全文", role=Role.CODE_REVIEWER
    )


def test_review_recheck_error_never_exposes_text_or_accepts_old_receipt(tmp_path: Path) -> None:
    diff = ("git_diff", {"include_status": True}, _HEADER.replace(" M ", "?? "))
    read = ("read_batch", {"items": [_FILE]}, "[1 ok]\nprivate")
    with (
        patch.object(check_tools, "git_status", return_value=f"?? {_FILE}"),
        patch("workbench.tools.source_tools.read_text", side_effect=OSError("private")),
        patch("workbench.tools.execution_evidence.log_event") as log,
    ):
        assert not _review(diff, read, root=tmp_path).review_complete
    log.assert_called_once_with(
        "agent.review.unavailable", "审查无法复核变更", role=Role.CODE_REVIEWER
    )


@pytest.mark.parametrize(
    "diff", ["", "[redacted]", _PATCH + "… [truncated]", "Binary files differ"]
)
def test_review_needs_complete_visible_content(diff: str) -> None:
    proof = _review(("git_diff", {"include_status": True}, _HEADER + diff))
    with pytest.raises(ValueError):
        check_verification(proof, Role.CODE_REVIEWER, None, _REPORT)


def test_review_coverage_requires_all_files_and_resets_on_status_change() -> None:
    initial = ("git_diff", {"include_status": True}, _HEADER + _PATCH)
    check_verification(_review(initial), Role.CODE_REVIEWER, None, _REPORT)
    status = _HEADER.replace("[git_diff]", "?? tests/test_added.py\n[git_diff]")
    tracked = ("git_diff", {"include_status": True, "path": _FILE}, status + _PATCH)
    added = ("read_batch", {"items": ["tests/test_added.py"]}, "[1 ok]\ncode")
    check_verification(_review(tracked, added), Role.CODE_REVIEWER, None, _REPORT)
    for proof in (
        _review(tracked),
        _review(initial, ("git_status", {}, f"M  {_FILE}")),
        _review(("git_diff", {}, "")),
        _review(("git_diff", {"path": _FILE}, _PATCH)),
        _review(tracked, added, ("git_status", {}, " M tests/test_other.py")),
        _review(tracked, added, (added[0], added[1], "[1 ok]\n[redacted]")),
        _review(tracked, added, (added[0], added[1], "[1 truncated]\ncode")),
        _review(tracked, (added[0], added[1], "[1 ok]\n[redacted]")),
        _review(tracked, (added[0], added[1], "[1 truncated]\ncode")),
    ):
        with pytest.raises(ValueError):
            check_verification(proof, Role.CODE_REVIEWER, None, _REPORT)


@pytest.mark.parametrize("args", [None, {"path": ["tests/test_demo.py"]}])
def test_invalid_review_arguments_are_known_tool_errors(args: object) -> None:
    from workbench.tools.execution_evidence import _Turn

    turn = _Turn(Path.cwd(), Role.CODE_REVIEWER)
    reply = agent_tools._result(error="invalid_arguments")
    turn.record("invalid", "git_diff", args, reply)
    turn.confirm(dict(id="invalid", status="failed", **reply))
    turn.finish(lambda _: pytest.fail("不得补签"))
    proof = turn.snapshot()
    assert proof.is_confirmed and proof.review_complete is False


def test_review_can_complete_a_truncated_global_diff_per_file() -> None:
    proof = _review(
        ("git_diff", {"include_status": True}, _HEADER + "… [truncated]"),
        ("git_diff", {"path": _FILE}, _PATCH),
    )
    assert proof.review_complete
    added = _review(
        ("git_diff", {"include_status": True}, _HEADER.replace(" M ", "?? ")),
        ("read_batch", {"items": [_FILE]}, "[1 ok]\ncode"),
    )
    assert added.review_complete
    with pytest.raises(ValueError):
        check_verification(VerificationEvidence(diff_read=True), Role.CODE_REVIEWER, None, _REPORT)


@pytest.mark.parametrize(
    "mode",
    ["complete", "manifest", "missing", "redacted", "wrong_path", "single_limit", "total_limit"],
)
def test_review_bundle_keeps_original_receipt_until_complete(mode: str, tmp_path: Path) -> None:
    from workbench.tools.execution_evidence import _Turn

    paths = [f"tests/test_bundle_{index}.py" for index in range(3)]
    status = "\n".join(f" M {path}" for path in paths)
    header = f"[git_status]\n{status}\n[git_diff]\n"
    args = {"include_status": True}
    reply = agent_tools._result(header + "… [truncated]", name="git_diff")
    length = 2800 if mode == "total_limit" else 1600
    diffs = {
        path: f"diff --git a/{path} b/{path}\n@@ -1 +1 @@\n-old\n+{'x' * length}\n"
        for path in paths
    }
    issue = {
        "missing": "",
        "redacted": diffs[paths[0]].replace("old", "[redacted]"),
        "wrong_path": diffs[paths[1]],
        "single_limit": diffs[paths[0]].replace("old", "x" * 4000),
    }
    if mode in issue:
        diffs[paths[0]] = issue[mode]

    def read(calls: list[tuple[str, object]]) -> Iterator[ToolBody]:
        assert calls == [*(("git_diff", {"path": path}) for path in paths), ("git_status", {})]
        for path in paths:
            yield decode_reply("git_diff", agent_tools._result(diffs[path], name="git_diff"))
        final_status = status.replace(" M ", "M  ") if mode == "manifest" else status
        yield ToolBody(status="ok", text=final_status, truncated=False)

    turn = _Turn(tmp_path, Role.CODE_REVIEWER)
    bundle = turn.expand_review_diff(reply, read, max_files=3)
    if mode != "complete":
        assert bundle is reply
        return
    assert bundle is not reply
    with pytest.raises(ValueError, match="工具回执无效"):
        decode_reply("git_diff", bundle)
    assert decode_reply("git_diff", bundle, allow_review_bundle=True).text == header + "".join(
        diffs.values()
    )
    tester = _Turn(tmp_path, Role.TEST_ENGINEER)
    with pytest.raises(ValueError, match="工具回执无效"):
        tester.record("test", "git_diff", args, bundle)
    with pytest.raises(ValueError, match="工具回执无效"):
        turn.record("path", "git_diff", {**args, "path": paths[0]}, bundle)
    turn.record("review", "git_diff", args, bundle)
    # 原来被截断的回执同样使用本轮编号，仍不能替代真正交付的正文。
    turn.confirm(dict(id="review", status="completed", **reply))
    turn.finish(lambda _: pytest.fail("不得补签"))
    assert not turn.snapshot().is_confirmed


def _event(session: _Session, method: str, **params: object) -> None:
    data = dict(
        method=method, params=dict(threadId=session.thread_id, turnId=session.turn_id, **params)
    )
    session.receive(json.dumps(data).encode())


def _run(
    action: Callable[[_Session], object],
    *,
    standard_tools: bool = True,
    role: Role = _ROLE,
    frontend: bool = False,
    preflight: bool = False,
) -> VerificationEvidence | None:
    root, command = codex_command("codex", True)

    def exchange(child: object, session: _Session, *args: object) -> None:
        session.receive(b'{"id":1,"result":{}}')
        session.receive(json.dumps(dict(id=2, result=_handshake(root))).encode())
        session.receive(b'{"id":3,"result":{"turn":{"id":"r"}}}')
        session.pending = b""
        _event(session, "turn/started", turn={"id": "r"})
        action(session)
        _event(session, "turn/completed", turn={"id": "r", "status": "completed"})

    with (
        request_context(),
        collect_evidence(role, frontend=frontend, preflight=preflight) as stage,
        patch.object(swe_driver, "_open_child"),
        patch.object(swe_driver, "_exchange", exchange),
        patch.object(swe_driver, "_finish"),
        patch.object(swe_driver, "is_request_tracked", return_value=True),
        patch.object(agent_tools, "is_request_tracked", return_value=True),
        patch("workbench.logger.codex_events.log_event"),
    ):
        swe_driver.run_metered(
            [*command, "-"],
            prompt=b"fake",
            cwd=root,
            env={},
            events=CodexEvents(role),
            warning_seconds=10,
            timeout=30,
            meter=TurnMeter(role.value),
            standard_tools=standard_tools,
            evaluation=False,
        )
    return stage.snapshot()


def _verify(session: _Session, **overrides: object) -> None:
    reply = agent_tools._result(f"{_NODE}: 3 passed")
    with patch.object(agent_tools, "call_tool", return_value=reply):
        _invoke_once(session, "run_tests", {"path": _NODE}, **overrides)


def _verify_frontend(session: _Session, *, failed: bool = False, tampered: bool = False) -> None:
    text = "Node OK: 2 files, 9 passed\ntsc OK\nVite OK: 3 assets, 512 bytes, sha256=" + "a" * 64
    reply = (
        agent_tools._result("测试失败", "check_failed", 1) if failed else agent_tools._result(text)
    )
    overrides: dict[str, object] = {"status": "failed" if failed else "completed"}
    if tampered:
        overrides["contentItems"] = agent_tools._result(text.replace("512", "513"))["contentItems"]
    with patch.object(agent_tools, "call_tool", return_value=reply):
        _invoke_once(session, "verify_frontend", {}, **overrides)


def _failure(
    session: _Session,
    summary: str = f"1 failed, 2 passed\n{_NODE}",
    *,
    combined: bool = False,
    exit_code: int = 1,
    overrides: dict[str, object] | None = None,
) -> None:
    name = "verify_python" if combined else "run_tests"
    args: dict[str, object] = {"path": _SOURCE, "tests": _NODE} if combined else {"path": _NODE}
    if combined:
        error = ToolError("check_failed", summary, exit_code)
        with pytest.raises(ToolError) as caught:
            check_tools.format_python_checks([_DIFF, "ruff OK", "mypy OK"], error)
        summary = caught.value.detail
    reply = agent_tools._result(summary, "check_failed", exit_code)
    with patch.object(agent_tools, "call_tool", return_value=reply):
        _invoke_once(session, name, args, **({"status": "failed"} | (overrides or {})))


def _edit(
    session: _Session,
    kind: str = "fileChange",
    *,
    complete: bool = True,
    edit_id: str = "edit",
    path: str = _FILE,
) -> None:
    item = dict(id=edit_id, type=kind, status="inProgress")
    _event(session, "item/started", item=item)
    if complete:
        edits = [
            {"path": name, "diff": "private-diff"}
            for name in (
                path,
                "tests/test_swe_hidden.py",
                "backend/config/settings.json",
                "../private.py",
                "not_in_status.py",
                "backend/token.py",
            )
        ]
        _event(session, "item/completed", item=dict(item, changes=edits, status="completed"))


def _python_check(
    session: _Session,
    diagnostic: str | None = None,
    *,
    path: str | list[str] = _FILE,
    tests: str | list[str] = _NODE,
    is_lint: bool = False,
    precheck: str = _DIFF,
    exit_code: int = 1,
    is_signed: bool = True,
) -> None:
    steps = [precheck, "ruff OK", "mypy OK"]
    overrides: dict[str, object] = {} if is_signed else {"contentItems": []}
    if diagnostic is None:
        names = tests if isinstance(tests, str) else ", ".join(tests)
        reply = agent_tools._result(
            check_tools.format_python_checks([*steps, f"{names}: 3 passed"])
        )
    else:
        error = ToolError("check_failed", diagnostic, exit_code)
        with pytest.raises(ToolError) as caught:
            check_tools.format_python_checks(steps[: 1 if is_lint else 2], error)
        failure = caught.value
        reply = agent_tools._result(failure.detail, failure.code, failure.exit_code)
        overrides["status"] = "failed"
    with patch.object(agent_tools, "call_tool", return_value=reply):
        _invoke_once(session, "verify_python", {"path": path, "tests": tests}, **overrides)


def _assertion_failure(
    session: _Session, *, combined: bool, node: str = _NODE, signed: bool = True
) -> None:
    message = f"1 failed, 2 passed\n{node}\n[1] L2 AssertionError"
    if combined:
        with pytest.raises(ToolError) as caught:
            check_tools.format_python_checks(
                [_DIFF, "ruff OK", "mypy OK"], ToolError("check_failed", message, 1)
            )
        message = caught.value.detail
    args: dict[str, object] = {"path": _SOURCE, "tests": _FILE} if combined else {"path": _FILE}
    reply = agent_tools._result(message, "check_failed", 1)
    overrides: dict[str, object] = {} if signed else {"contentItems": []}
    with patch.object(agent_tools, "call_tool", return_value=reply):
        _invoke_once(
            session,
            "verify_python" if combined else "run_tests",
            args,
            status="failed",
            **overrides,
        )


def _patch_source(session: _Session, *paths: str, key: str = "source") -> None:
    item = dict(id=key, type="fileChange", status="inProgress")
    _event(session, "item/started", item=item)
    edits = [{"path": path, "kind": {"type": "update"}, "diff": "-a\n+b"} for path in paths]
    _event(session, "item/completed", item=dict(item, status="completed", changes=edits))


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("before", True),
        ("fixture", True),
        ("assertion", True),
        ("fixture_then_assertion", True),
        ("after", False),
        ("mixed_patch", False),
        ("overlap", False),
        ("unconfirmed", False),
        ("tool_failure", False),
        ("shell", False),
    ],
)
def test_preflight_uses_signed_test_before_first_production_patch(
    scenario: str, expected: bool
) -> None:
    def exercise(session: _Session) -> None:
        if scenario == "after":
            _patch_source(session, _SOURCE, key="early")
        elif scenario in ("fixture", "fixture_then_assertion"):
            _patch_source(session, _FILE, key="fixture")
        elif scenario == "mixed_patch":
            _patch_source(session, _FILE, _SOURCE, key="mixed")
        elif scenario == "shell":
            item = dict(id="shell", type="commandExecution", status="inProgress")
            _event(session, "item/started", item=item)
            _event(session, "item/completed", item=dict(item, status="completed"))
        elif scenario == "overlap":
            item = dict(id="early", type="fileChange", status="inProgress")
            _event(session, "item/started", item=item)
        if scenario in ("assertion", "fixture_then_assertion"):
            _failure(session, f"1 failed\n{_NODE}\n[1] L2 AssertionError")
        elif scenario == "tool_failure":
            _failure(session, "fixture unavailable")
        else:
            reply = agent_tools._result(f"{_NODE}: 1 passed")
            override = {"contentItems": agent_tools._result("different")["contentItems"]}
            with patch.object(agent_tools, "call_tool", return_value=reply):
                _invoke_once(
                    session,
                    "run_tests",
                    {"path": _NODE},
                    **(override if scenario == "unconfirmed" else {}),
                )
        if scenario == "overlap":
            _event(
                session,
                "item/completed",
                item={
                    **item,
                    "status": "completed",
                    "changes": [{"path": _SOURCE, "kind": {"type": "update"}, "diff": "-a\n+b"}],
                },
            )
        _patch_source(session, _SOURCE)
        _verify(session)

    proof = _run(exercise, role=_BACKEND, preflight=True)
    assert proof is not None and proof.preflight_verified is expected
    if scenario == "fixture_then_assertion":
        assert proof.is_confirmed


def test_late_preflight_signature_cannot_reorder_the_patch() -> None:
    from workbench.tools.execution_evidence import _Turn

    turn = _Turn(Path.cwd(), _BACKEND, preflight=True)
    reply = agent_tools._result(f"{_NODE}: 1 passed")
    turn.record("test", "run_tests", {"path": _NODE}, reply)
    patch_item = {"id": "patch", "type": "fileChange", "status": "inProgress"}
    turn.observe_native(patch_item, False)
    turn.observe_native(
        {
            **patch_item,
            "status": "completed",
            "changes": [{"path": _SOURCE, "kind": {"type": "update"}, "diff": "-a\n+b"}],
        },
        True,
    )
    turn.confirm(dict(id="test", status="completed", **reply))
    turn.finish(lambda _: pytest.fail("不得补签"))
    assert turn.snapshot().is_confirmed and not turn.snapshot().preflight_verified


@pytest.mark.parametrize("scenario", ["verified", "missing", "nonstandard", "legacy"])
def test_host_preflight_gate_keeps_independent_business_receipts(
    cli: Mock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    settings = get_development_settings().model_copy(update={"standard_tools": True})
    monkeypatch.setattr("backend.config._development", settings)
    marked = scenario != "legacy"
    document = {
        **_DOCUMENT,
        "acceptance": (
            [{**_CASES[0], "requires_preflight": True}, *_CASES[1:]] if marked else _CASES
        ),
    }
    _set_replies(
        cli,
        _decision("execution", _BACKEND),
        json.dumps(document),
        _development_plan(_BACKEND_TASK),
        _completed("开发完毕", verification="声称已按顺序运行开工测试"),
        _PASSED,
        _AUDIT,
    )
    proof = VerificationEvidence(tests_passed=1, verified_targets=(_FILE,))
    development = (
        None
        if scenario == "nonstandard"
        else proof.model_copy(update={"preflight_verified": scenario == "verified"})
    )
    review = VerificationEvidence(diff_read=True, review_complete=True)
    with (
        patch("workbench.models.codex_process.run_metered", side_effect=cli),
        patch(
            "workbench.tools.execution_evidence._Stage.snapshot",
            side_effect=[development, proof, review],
        ),
    ):
        result = run_development(ChatRequest(text="按城市筛选岗位"), execute=True)
    assert result.request_id
    task = get_development_task(result.request_id)
    assert task is not None
    state = task.state
    is_blocked = scenario in ("missing", "nonstandard")
    assert result.status == ("unavailable" if is_blocked else "routed")
    assert state.status == ("blocked" if is_blocked else "completed")
    assert state.reports[-1].status == "completed"
    assert next(run for run in state.receipt_runs() if run.phase == "test").proof == proof
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1:8765") as client:
        response = client.get(
            f"/api/tasks/{result.request_id}", headers={"Sec-Fetch-Site": "same-origin"}
        )
    assert response.status_code == 200
    detail = response.json()
    assert detail["preflight_checks"] == (
        [{"task_id": 1, "verified": scenario == "verified"}] if marked else []
    )
    assert all(
        "proof" not in run and "standard_tools" not in run for run in detail["dispatch_runs"]
    )
    assert get_development_task(result.request_id) == task
    prompts = [
        call.kwargs.get("prompt", call.kwargs.get("input")).decode() for call in cli.call_args_list
    ]
    assert ('"requires_preflight":true' in prompts[3]) is marked
    assert '"requires_preflight":true' not in prompts[4]
    assert "独测无需取得这些宿主记录" in prompts[4]
    assert len(prompts) == (5 if is_blocked else 6)
    if is_blocked:
        assert state.review is None and state.stop_reason == "preflight_unverified"
        assert state.receipt_runs()[-1].phase == "test"
        with pytest.MonkeyPatch.context() as guard:
            guard.setattr(cli, "side_effect", AssertionError("不得续跑受阻任务"))
            resumed = resume_development(
                result.request_id, expected_revision=task.revision, execute=True
            )
        assert resumed.status == "unavailable"
        assert get_development_task(result.request_id) == task
        assert "宿主无法核实开工测试" in (tmp_path / "llm.jsonl").read_text(encoding="utf8")


@pytest.mark.parametrize(
    ("roles", "standard_tools", "saved_plan", "unsupported"),
    [
        ((_FRONTEND,), True, False, "T1"),
        ((_BACKEND,), False, False, "T1"),
        ((_BACKEND, _FRONTEND), True, False, "T2"),
        ((_FRONTEND,), True, True, "T1"),
    ],
)
def test_unsupported_preflight_stops_before_any_write_role(
    cli: Mock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    roles: tuple[Role, ...],
    standard_tools: bool,
    saved_plan: bool,
    unsupported: str,
) -> None:
    settings = get_development_settings().model_copy(update={"standard_tools": standard_tools})
    monkeypatch.setattr("backend.config._development", settings)
    document = {
        **_DOCUMENT,
        "acceptance": [{**_CASES[0], "requires_preflight": True}, *_CASES[1:]],
    }
    plan = _development_plan(*({**_BACKEND_TASK, "role": role} for role in roles))
    rework_replies = (plan,) if roles == (_BACKEND, _FRONTEND) else ()
    _set_replies(
        cli,
        _decision("execution", *roles),
        json.dumps(document),
        plan,
        *rework_replies,
    )
    with patch("workbench.models.codex_process.run_metered", side_effect=cli):
        if saved_plan:
            with (
                patch("workbench.workflow.intent.intent_router.run_plan", side_effect=SystemExit),
                pytest.raises(SystemExit),
            ):
                run_development(ChatRequest(text="按城市筛选岗位"), execute=True)
            (request_id,) = list_development_task_ids()
            pending = get_development_task(request_id)
            assert pending and pending.state.status == "ready" and pending.state.breakdown
            cli.reset_mock()
            result = resume_development(
                request_id, expected_revision=pending.revision, execute=True
            )
            cli.assert_not_called()
            assert result.request_id == request_id
        else:
            result = run_development(ChatRequest(text="按城市筛选岗位"), execute=True)
            _assert_permissions(cli, ["read-only"] * (3 + len(rework_replies)))

    assert result.status == "unavailable" and result.request_id
    assert "无法签收开工测试" in result.message and f"开发项 {unsupported}。" in result.message
    stopped = get_development_task(result.request_id)
    assert stopped and stopped.state.status == "blocked"
    assert stopped.state.stop_reason == "preflight_unsupported"
    assert (stopped.state.plan_rework is not None) is bool(rework_replies)
    assert not stopped.state.reports and stopped.state.repair_rounds == 0
    assert {run.phase for run in stopped.state.dispatch_runs} <= {"document", "breakdown"}
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1:8765") as client:
        detail = client.get(
            f"/api/tasks/{result.request_id}", headers={"Sec-Fetch-Site": "same-origin"}
        ).json()
    assert detail["stop_reason"] == "preflight_unsupported" and detail["actions"] == []


def test_unsupported_remaining_preflight_preserves_saved_development_receipt(cli: Mock) -> None:
    document = {
        **_DOCUMENT,
        "acceptance": [_CASES[0], {**_CASES[1], "requires_preflight": True}, *_CASES[2:]],
    }
    _set_replies(
        cli,
        _decision("execution", _BACKEND, _FRONTEND),
        json.dumps(document),
        _development_plan(
            {**_BACKEND_TASK, "case_ids": [1]},
            {
                **_BACKEND_TASK,
                "role": _FRONTEND,
                "case_ids": list(range(2, len(_CASES) + 1)),
                "dependsOn": [1],
            },
        ),
    )

    def checkpoint(dispatch: role_dispatch.RoleDispatch, *_: object) -> None:
        dispatch.save(reports=(_REPORT,))
        raise SystemExit

    with patch("workbench.models.codex_process.run_metered", side_effect=cli):
        with (
            patch("workbench.workflow.intent.intent_router.run_plan", side_effect=checkpoint),
            pytest.raises(SystemExit),
        ):
            run_development(ChatRequest(text="模拟误派后续验收"), execute=True)
        (request_id,) = list_development_task_ids()
        pending = get_development_task(request_id)
        assert pending and pending.state.completed_ids == (1,)
        cli.reset_mock()
        result = resume_development(request_id, expected_revision=pending.revision, execute=True)

    assert result.status == "unavailable" and result.request_id == request_id
    stopped = get_development_task(request_id)
    assert stopped and stopped.state.stop_reason == "preflight_unsupported"
    assert stopped.state.reports == (_REPORT,) and stopped.state.completed_ids == (1,)
    cli.assert_not_called()


def test_task_detail_keeps_signed_preflight_when_test_receipt_is_missing(
    cli: Mock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_development_settings().model_copy(update={"standard_tools": True})
    monkeypatch.setattr("backend.config._development", settings)
    document = {
        **_DOCUMENT,
        "acceptance": [{**_CASES[0], "requires_preflight": True}, *_CASES[1:]],
    }
    _set_replies(
        cli,
        _decision("execution", _BACKEND),
        json.dumps(document),
        _development_plan(_BACKEND_TASK),
        _completed("开发完毕"),
        "没有合规的独立测试回执",
    )
    proof = VerificationEvidence(tests_passed=1, verified_targets=(_FILE,))
    development = proof.model_copy(update={"preflight_verified": True})
    with (
        patch("workbench.models.codex_process.run_metered", side_effect=cli),
        patch(
            "workbench.tools.execution_evidence._Stage.snapshot", side_effect=[development, proof]
        ),
    ):
        result = run_development(ChatRequest(text="按城市筛选岗位"), execute=True)
    assert result.request_id and result.status == "error"
    task = get_development_task(result.request_id)
    assert task is not None
    state = task.state
    assert state.status == "unconfirmed" and state.stop_reason == "invalid_receipt"
    assert state.dispatch_runs[-1].phase == "test" and state.dispatch_runs[-1].proof == proof
    assert state.receipt_runs() == () and state.missing_preflight_ids() == (1,)
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1:8765") as client:
        response = client.get(
            f"/api/tasks/{result.request_id}", headers={"Sec-Fetch-Site": "same-origin"}
        )
    assert response.status_code == 200
    detail = response.json()
    assert detail["preflight_checks"] == [{"task_id": 1, "verified": True}]
    assert all(receipt["kind"] == "development" for receipt in detail["receipts"])
    assert detail["actions"] == ["cancel"] and get_development_task(result.request_id) == task


@pytest.mark.parametrize("combined", [True, False])
@pytest.mark.parametrize("scenario", ["parameterized", "direct", "helper"])
def test_diagnostic_hint_cannot_clear_unknown_failure(combined: bool, scenario: str) -> None:
    def execute(session: _Session) -> None:
        parameterized = scenario == "parameterized"
        message = "assert True is None" if parameterized else "sqlite3.OperationalError: PRIVATE"
        suffix = "[PRIVATE]" if parameterized else ""
        path = _SOURCE if scenario == "helper" else _FILE
        lines = [
            "=== FAILURES ===",
            f"E   {message}",
            f"{path}:2: {message}",
            "=== short test summary info ===",
            f"FAILED {_NODE}{suffix} - {message}",
            "1 failed",
        ]
        source = "def test_private():\n    pass\n"
        with patch.object(check_tools, "read_text", return_value=source) as read:
            detail = check_tools._failure_detail(session.cwd, [_NODE], lines, lines[-1])
        read.assert_called_once_with(session.cwd, _FILE)
        if scenario == "helper":
            assert _SOURCE not in detail and "非出错行" in detail
        assert "PRIVATE" not in detail and "True" not in detail
        assert ("AssertionError" if parameterized else "sqlite3.OperationalError") in detail
        _failure(session, detail, combined=combined)
        _patch_source(session, _SOURCE)
        _python_check(session, path=_SOURCE, tests=[_FILE, _NODE])

    result = _run(execute, role=_BACKEND)
    assert result and not result.is_confirmed and not result.has_verified
    with pytest.raises(ValueError, match="签收未确认"):
        check_verification(result, _BACKEND, None, _REPORT)


@pytest.mark.parametrize("combined", [True, False])
def test_only_source_fix_with_signed_node_recheck_can_resolve_assertion(combined: bool) -> None:
    def execute(session: _Session) -> None:
        _assertion_failure(session, combined=combined)
        assert session.evidence is not None
        hint = session.evidence.recovery_hint(claimed_complete=False)
        assert (hint is not None) == (session.evidence.role == _BACKEND)
        _patch_source(session, _SOURCE)
        _python_check(session, path=_SOURCE, tests=[_FILE, _NODE])
        assert session.evidence.recovery_hint(claimed_complete=True) is None

    result = _run(execute, role=_BACKEND)
    assert result == VerificationEvidence(changes=1, tests_passed=3, verified_targets=(_FILE,))
    check_verification(result, _BACKEND, None, _REPORT)
    assert "test_private" not in result.model_dump_json()
    independent = _run(execute)
    assert independent and independent.failed == 1 and not independent.has_verified


@pytest.mark.parametrize("signed", [True, False])
def test_rejected_check_input_can_be_corrected_only_with_matching_receipt(signed: bool) -> None:
    def execute(session: _Session) -> None:
        _verify(session)
        reply = agent_tools._result(error="invalid_test")
        overrides: dict[str, Any] = {} if signed else {"contentItems": []}
        with patch.object(agent_tools, "call_tool", return_value=reply):
            _invoke_once(session, "run_tests", {"path": "wrong"}, status="failed", **overrides)
        assert session.evidence is not None
        hint = session.evidence.recovery_hint(claimed_complete=False)
        assert (hint is not None) is signed
        _python_check(session)
        assert session.evidence.recovery_hint(claimed_complete=True) is None

    result = _run(execute, role=_BACKEND)
    assert result and result.has_verified is signed


def test_missing_final_check_requires_confirmed_changes_and_completion_claim() -> None:
    def execute(session: _Session) -> None:
        assert session.evidence is not None
        assert session.evidence.recovery_hint(claimed_complete=True) is None
        _patch_source(session, _SOURCE)
        assert session.evidence.recovery_hint(claimed_complete=False) is None
        assert session.evidence.recovery_hint(claimed_complete=True) is not None

    result = _run(execute, role=_BACKEND)
    assert result and result.is_confirmed and not result.has_verified


@pytest.mark.parametrize(
    "case", ["assertion", "input", "exhausted", "unknown", "unverified_edit", "complete", "budget"]
)
def test_managed_developer_can_recover_in_one_live_thread(tmp_path: Path, case: str) -> None:
    root, command = codex_command("codex", True, native_role=True)
    output = tmp_path / "reply.json"
    exchanges: list[tuple[object, _Session]] = []

    def respond(session: _Session, number: int, result: dict[str, Any]) -> None:
        session.receive(json.dumps(dict(id=number, result=result)).encode())

    def exchange(child: object, session: _Session, *args: object) -> None:
        exchanges.append((child, session))
        first = len(exchanges) == 1
        last = dict(inputTokens=35, cachedInputTokens=2, outputTokens=8, reasoningOutputTokens=3)
        if first:
            respond(session, 1, {})
            respond(session, 2, _native_handshake(root, ephemeral=True))
        request = json.loads(session.pending)
        assert request["method"] == "turn/start"
        assert request["params"]["threadId"] == session.thread_id
        assert request["params"]["outputSchema"] == {}
        turn_id = "initial" if first else "continue"
        respond(session, request["id"], {"turn": {"id": turn_id}})
        session.pending = b""
        if not first:
            session.receive(
                json.dumps(
                    dict(
                        method="thread/tokenUsage/updated",
                        params=dict(
                            threadId=session.thread_id,
                            turnId="initial",
                            tokenUsage={"total": last},
                        ),
                    )
                ).encode()
            )
        _event(session, "turn/started", turn={"id": turn_id})
        if first and case == "input":
            with patch.object(
                agent_tools, "call_tool", return_value=agent_tools._result(error="invalid_test")
            ):
                _invoke_once(session, "run_tests", {"path": "wrong"}, status="failed")
        elif first and case == "unknown":
            _verify(session, contentItems=[])
        elif first and case == "unverified_edit":
            _patch_source(session, _SOURCE, "../out_of_scope.py")
        elif case == "exhausted" or (first and case in ("assertion", "budget")):
            _assertion_failure(session, combined=True)
        else:
            if case == "assertion":
                _patch_source(session, _SOURCE)
            _python_check(session, path=_SOURCE, tests=[_FILE, _NODE])
        total = {key: value * len(exchanges) for key, value in last.items()}
        _event(session, "thread/tokenUsage/updated", tokenUsage={"total": total, "last": last})
        _event(
            session,
            "item/completed",
            item=dict(
                type="agentMessage",
                id=f"message-{turn_id}",
                phase="final_answer",
                text=_completed(turn_id),
            ),
        )
        _event(session, "turn/completed", turn={"id": turn_id, "status": "completed"})

    schema = tmp_path / "schema.json"
    schema.write_text("{}", encoding="utf8")
    with (
        request_context(),
        collect_evidence(_BACKEND) as stage,
        patch.object(swe_driver, "_open_child") as opened,
        patch.object(swe_driver, "_exchange", exchange),
        patch.object(swe_driver, "_finish") as finish,
        patch.object(swe_driver, "is_request_tracked", return_value=True),
        patch.object(agent_tools, "is_request_tracked", return_value=True),
        patch("workbench.logger.codex_events.log_event"),
    ):
        swe_driver.run_metered(
            [*command, "--output-schema", str(schema), "--output-last-message", str(output), "-"],
            prompt=b"fake",
            cwd=root,
            env={},
            events=CodexEvents(_BACKEND),
            warning_seconds=10,
            timeout=None,
            meter=TurnMeter(_BACKEND.value),
            standard_tools=True,
            evaluation=False,
            native_role=True,
            development_recovery_budget=1 if case == "budget" else 500,
        )
    continues = case in ("assertion", "input", "exhausted")
    assert len(exchanges) == 1 + continues
    assert all(
        child is exchanges[0][0] and session is exchanges[0][1] for child, session in exchanges
    )
    opened.assert_called_once()
    finish.assert_called_once()
    assert json.loads(output.read_text("utf8"))["message"] == (
        "continue" if continues else "initial"
    )
    proof = stage.snapshot()
    assert proof and proof.has_verified is (case in ("assertion", "input", "complete"))
    if case == "unknown":
        assert not proof.is_confirmed


@pytest.mark.parametrize(
    "case",
    [
        "malformed",
        "valid",
        "blocked",
        "defects",
        "contradictory",
        "standalone",
        "unknown",
        "stale",
        "missing_frontend",
        "missing_python",
        "budget",
        "extra_tool",
        "still_invalid",
        "changed_conclusion",
    ],
)
def test_independent_test_can_correct_only_completed_receipt_format(
    tmp_path: Path, case: str
) -> None:
    root, command = codex_command("codex", True, native_role=True)
    schema = tmp_path / "schema.json"
    schema.write_text("{}", encoding="utf8")
    output = tmp_path / "reply.json"
    invalid = {**json.loads(_PASSED), "reuse_review": {"unexpected": "private-original-value"}}
    original = {
        "valid": _PASSED,
        "blocked": json.dumps(
            {**json.loads(_PASSED), "status": "blocked", "passed": False, "reuse_review": None}
        ),
        "defects": _defects(1),
        "contradictory": json.dumps({**invalid, "passed": False}),
    }.get(case, json.dumps(invalid))
    correction = {
        "still_invalid": original,
        "changed_conclusion": _defects(1),
    }.get(case, _PASSED)
    if case == "changed_conclusion":
        assert parse_role_output(IndependentTestReport, correction).status == "defects"
    exchanges: list[tuple[object, _Session]] = []

    def exchange(child: object, session: _Session, *args: object) -> None:
        exchanges.append((child, session))
        first = len(exchanges) == 1
        if first:
            session.receive(b'{"id":1,"result":{}}')
            result = _native_handshake(root, ephemeral=True)
            session.receive(json.dumps(dict(id=2, result=result)).encode())
        request = json.loads(session.pending)
        parameters = request["params"]
        assert request["method"] == "turn/start"
        assert parameters["threadId"] == session.thread_id
        assert parameters["outputSchema"] == {}
        if not first:
            assert parameters["permissions"] == ":read-only"
            instruction = parameters["input"][0]["text"]
            assert "reuse_review" in instruction
            assert "private-original-value" not in instruction
        turn_id = "initial" if first else "continue"
        response = {"id": request["id"], "result": {"turn": {"id": turn_id}}}
        session.receive(json.dumps(response).encode())
        session.pending = b""
        _event(session, "turn/started", turn={"id": turn_id})
        if first:
            if case != "missing_python":
                _verify(session, **({"contentItems": []} if case == "unknown" else {}))
            if case != "missing_frontend":
                _verify_frontend(session)
            if case == "stale":
                _patch_source(session, _SOURCE)
        elif case == "extra_tool":
            _invoke_once(session, "run_tests", {"path": _NODE})
        last = dict(inputTokens=35, cachedInputTokens=2, outputTokens=8, reasoningOutputTokens=3)
        total = {name: value * len(exchanges) for name, value in last.items()}
        _event(session, "thread/tokenUsage/updated", tokenUsage={"total": total, "last": last})
        _event(
            session,
            "item/completed",
            item=dict(
                type="agentMessage",
                id=f"message-{turn_id}",
                phase="final_answer",
                text=original if first else correction,
            ),
        )
        _event(session, "turn/completed", turn={"id": turn_id, "status": "completed"})

    def run() -> None:
        swe_driver.run_metered(
            [*command, "--output-schema", str(schema), "--output-last-message", str(output), "-"],
            prompt=b"fake",
            cwd=root,
            env={},
            events=CodexEvents(_ROLE),
            warning_seconds=10,
            timeout=None,
            meter=TurnMeter(_ROLE.value),
            standard_tools=True,
            evaluation=False,
            native_role=True,
            development_recovery_budget=1 if case == "budget" else 1000,
            test_receipt_recovery=case != "standalone",
        )

    with (
        request_context(),
        collect_evidence(_ROLE, frontend=True) as stage,
        patch.object(swe_driver, "_open_child") as opened,
        patch.object(swe_driver, "_exchange", exchange),
        patch.object(swe_driver, "_finish"),
        patch.object(swe_driver, "is_request_tracked", return_value=True),
        patch.object(agent_tools, "is_request_tracked", return_value=True),
        patch("workbench.logger.codex_events.log_event"),
    ):
        if case == "extra_tool":
            with pytest.raises(MonitoringInterruptedError):
                run()
        else:
            run()
    continues = case in ("malformed", "extra_tool", "still_invalid", "changed_conclusion")
    assert len(exchanges) == 1 + continues
    assert all(
        child is exchanges[0][0] and session is exchanges[0][1] for child, session in exchanges
    )
    opened.assert_called_once()
    proof = stage.snapshot()
    assert proof is not None
    if case == "extra_tool":
        assert not output.exists() and not proof.is_confirmed
    else:
        reply = output.read_text("utf8")
        assert reply == (_PASSED if case == "malformed" else original)
        if case == "malformed":
            assert proof.tests_passed == 3 and proof.frontend_passed is True
            assert parse_role_output(IndependentTestReport, reply).passed
        elif case in ("still_invalid", "changed_conclusion"):
            assert proof.tests_passed == 3 and proof.frontend_passed is True
            with pytest.raises(ValidationError):
                parse_role_output(IndependentTestReport, reply)


@pytest.mark.parametrize(
    "case", ["missing", "incomplete", "stale", "changed", "blocked", "invalid", "unknown", "budget"]
)
def test_managed_review_recovers_only_signed_missing_diffs(tmp_path: Path, case: str) -> None:
    role = Role.CODE_REVIEWER
    root, command = codex_command("codex", False, native_role=True)
    schema = tmp_path / "schema.json"
    schema.write_text("{}", encoding="utf8")
    output = tmp_path / "reply.json"
    status = f" M {_FILE}\n M {_SOURCE}"
    current = {
        _FILE: _PATCH,
        _SOURCE: f"diff --git a/{_SOURCE} b/{_SOURCE}\n@@ -1 +1,100 @@\n"
        + ("+" + "x" * 46 + "\n") * 100,
    }
    exchanges: list[tuple[object, _Session]] = []

    def read(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "git_status":
            return agent_tools._result(status, name=name)
        if args.get("include_status"):
            return agent_tools._result(
                f"[git_status]\n{status}\n[git_diff]\n… [truncated]", name=name
            )
        diff = current[args["path"]]
        if (start := args.get("page_start")) is not None:
            digest = sha256(diff.encode()).hexdigest()
            assert args.get("page_digest", digest) == digest
            end = min(start + 3800, len(diff))
            diff = f"[git_diff_page {digest} {start} {end} {len(diff)}]\n" + diff[start:end]
        return agent_tools._result(diff, name=name)

    def batch(*args: Any) -> list[dict[str, Any]]:
        return [read(name, parameters) for name, parameters in args[-1]]

    def exchange(child: object, session: _Session, *args: object) -> None:
        exchanges.append((child, session))
        first = len(exchanges) == 1
        if first:
            session.receive(b'{"id":1,"result":{}}')
            session.receive(
                json.dumps(
                    dict(id=2, result=_native_handshake(root, ephemeral=True, write=False))
                ).encode()
            )
        request = json.loads(session.pending)
        assert request["method"] == "turn/start"
        assert request["params"]["threadId"] == session.thread_id
        turn_id = "initial" if first else "continue"
        session.receive(
            json.dumps(dict(id=request["id"], result={"turn": {"id": turn_id}})).encode()
        )
        session.pending = b""
        _event(session, "turn/started", turn={"id": turn_id})
        if first:
            _invoke_once(session, "git_diff", {"include_status": True})
            overrides: dict[str, Any] = {"contentItems": []} if case == "unknown" else {}
            _invoke_once(session, "git_diff", {"path": _FILE}, **overrides)
            if case == "stale":
                current[_FILE] = _PATCH.replace("+new", "+edited")
        else:
            instruction = request["params"]["input"][0]["text"]
            assert _SOURCE in instruction and _FILE not in instruction
            assert not session.can_write
            if case == "changed":
                current[_SOURCE] = current[_SOURCE].replace("x" * 46, "y" * 46)
            page_args: dict[str, Any] = {"path": _SOURCE, "page_start": 0}
            while True:
                result = _invoke_once(session, "git_diff", page_args)
                page = check_tools.parse_diff_page(decode_reply("git_diff", result).text)
                assert page is not None
                if page.end == page.total or case == "incomplete":
                    break
                page_args.update(page_start=page.end, page_digest=page.digest)
        last = dict(inputTokens=35, cachedInputTokens=2, outputTokens=8, reasoningOutputTokens=3)
        total = {key: value * len(exchanges) for key, value in last.items()}
        _event(session, "thread/tokenUsage/updated", tokenUsage={"total": total, "last": last})
        text = json.dumps(
            dict(
                status="blocked" if case == "blocked" else "completed", message=turn_id, defects=[]
            )
        )
        _event(
            session,
            "item/completed",
            item=dict(
                type="agentMessage",
                id=f"message-{turn_id}",
                phase="final_answer",
                text="invalid" if case == "invalid" else text,
            ),
        )
        _event(session, "turn/completed", turn={"id": turn_id, "status": "completed"})

    with (
        request_context(),
        collect_evidence(role) as stage,
        patch.object(swe_driver, "_open_child") as opened,
        patch.object(swe_driver, "_exchange", exchange),
        patch.object(swe_driver, "_finish") as finish,
        patch.object(swe_driver, "is_request_tracked", return_value=True),
        patch.object(agent_tools, "is_request_tracked", return_value=True),
        patch.object(agent_tools, "call_read_batch", side_effect=batch),
        patch.object(agent_tools, "recheck_review_batch", side_effect=batch),
        patch("workbench.logger.codex_events.log_event"),
    ):
        swe_driver.run_metered(
            [*command, "--output-schema", str(schema), "--output-last-message", str(output), "-"],
            prompt=b"fake",
            cwd=root,
            env={},
            events=CodexEvents(role),
            warning_seconds=10,
            timeout=60,
            meter=TurnMeter(role.value),
            standard_tools=True,
            evaluation=False,
            native_role=True,
            development_recovery_budget=1 if case == "budget" else 1000,
        )

    continues = case in ("missing", "incomplete", "changed")
    assert len(exchanges) == 1 + continues
    assert all(child is exchanges[0][0] and s is exchanges[0][1] for child, s in exchanges)
    opened.assert_called_once()
    finish.assert_called_once()
    proof = stage.snapshot()
    assert proof and proof.review_complete is (None if case == "unknown" else case == "missing")
    assert proof.is_confirmed is (case != "unknown")
    if continues:
        assert json.loads(output.read_text("utf8"))["message"] == "continue"


@pytest.mark.parametrize(
    "scenario",
    [
        "no_patch",
        "mixed",
        "config",
        "unknown_path",
        "shell",
        "other_source",
        "missing_source",
        "no_node",
        "no_file",
        "unsigned_failure",
        "unsigned_pass",
        "late_edit",
        "no_precheck",
        "new_failure",
        "no_diagnosis",
        "environment",
    ],
)
def test_unresolved_assertions_cannot_be_cleared_by_later_success(scenario: str) -> None:
    def execute(session: _Session) -> None:
        if scenario == "environment":
            _failure(session, f"1 failed\n{_NODE}\n[1] L2 PermissionError")
        elif scenario == "no_diagnosis":
            _failure(session)
        else:
            _assertion_failure(session, combined=True, signed=scenario != "unsigned_failure")
        if scenario == "shell":
            _edit(session, "commandExecution")
        other = "backend/jobs/job_import.py"
        if scenario != "no_patch":
            paths = {
                "mixed": (_SOURCE, _FILE),
                "config": (_SOURCE, "backend/conftest.py"),
                "unknown_path": (_SOURCE, "../unknown.py"),
                "other_source": (other,),
            }.get(scenario, (_SOURCE,))
            _patch_source(session, *paths)
        if scenario == "new_failure":
            _assertion_failure(session, combined=True, node=_FILE + "::test_new")
            _patch_source(session, _SOURCE, key="second")
        _python_check(
            session,
            path=other if scenario == "missing_source" else [_SOURCE, other],
            tests=_FILE
            if scenario == "no_node"
            else _NODE
            if scenario == "no_file"
            else [_FILE, _NODE],
            is_signed=scenario != "unsigned_pass",
            precheck="unknown" if scenario == "no_precheck" else _DIFF,
        )
        if scenario == "late_edit":
            _patch_source(session, _SOURCE, key="later")
            _verify(session)

    result = _run(execute, role=_BACKEND)
    assert result and result.failed and not result.has_verified
    if scenario in {"unsigned_failure", "unsigned_pass", "environment"}:
        assert not result.is_confirmed and not result.has_test_failure


@pytest.mark.parametrize("is_lint", [True, False])
def test_backend_static_failure_recovers_after_patch_and_full_check(is_lint: bool) -> None:
    def execute(session: _Session) -> None:
        _python_check(session, f"{_FILE}:3:2 F401" if is_lint else _MYPY, is_lint=is_lint)
        _edit(session)
        _python_check(session)

    result = _run(execute, role=_BACKEND)
    assert result == VerificationEvidence(changes=1, tests_passed=3, verified_targets=(_FILE,))
    check_verification(result, _BACKEND, None, _REPORT)


@pytest.mark.parametrize(
    "scenario",
    [
        "failed_only",
        "no_edit",
        "other_file",
        "prior_edit",
        "less_source",
        "less_nodes",
        "tests_only",
        "edit_after_pass",
    ],
)
def test_backend_static_failure_requires_current_full_recheck(scenario: str) -> None:
    sources = [_FILE, "demo.py"]
    nodes = [_NODE, _FILE + "::test_other"] if scenario == "less_nodes" else _NODE

    def execute(session: _Session) -> None:
        if scenario == "prior_edit":
            _edit(session, edit_id="before")
        _python_check(session, _MYPY, path=sources, tests=nodes)
        if scenario == "failed_only":
            return
        if scenario != "no_edit":
            _edit(session, path="demo.py" if scenario in {"other_file", "prior_edit"} else _FILE)
        if scenario != "tests_only":
            _python_check(
                session,
                path=_FILE if scenario == "less_source" else sources,
            )
        if scenario == "edit_after_pass":
            _edit(session, edit_id="after")
        if scenario in {"tests_only", "edit_after_pass"}:
            _verify(session)

    result = _run(execute, role=_BACKEND)
    assert result and result.is_confirmed and not result.has_test_failure
    assert result.failed == 1 and not result.has_verified and not result.verified_targets
    with pytest.raises(ValueError, match="缺少.*测试证据"):
        check_verification(result, _BACKEND, None, _REPORT)


@pytest.mark.parametrize(
    "scenario", ["receipt", "recheck_receipt", "exit", "summary", "outside", "precheck", "tester"]
)
def test_unknown_static_failure_stays_unknown_after_recheck(scenario: str) -> None:
    def execute(session: _Session) -> None:
        invalid = {"summary": "1 failed", "outside": "other.py:3 [assignment]"}
        _python_check(
            session,
            invalid.get(scenario, _MYPY),
            precheck="invalid" if scenario == "precheck" else _DIFF,
            exit_code=2 if scenario == "exit" else 1,
            is_signed=scenario != "receipt",
        )
        _edit(session)
        _python_check(session, is_signed=scenario != "recheck_receipt")

    result = _run(execute, role=_ROLE if scenario == "tester" else _BACKEND)
    assert result and not result.is_confirmed and not result.has_test_failure
    assert not result.has_verified and not result.verified_targets


def test_verify_and_intersect_current_edits_with_visible_status() -> None:
    def execute(session: _Session) -> None:
        _edit(session)
        _verify(session)
        status = (
            f"[git_status]\n?? {_FILE}\n M unrelated.py\n M backend/config/settings.json\n"
            " M backend/token.py\n M tests/test_swe_hidden.py\n[git_diff]\n"
        )
        reply = agent_tools._result(status + "private-diff" * 420)
        with patch.object(agent_tools, "call_read_batch", return_value=[reply]):
            _invoke_once(session, "git_diff", {"include_status": True})

    result = _run(execute)
    assert result and result.has_verified and result.diff_read
    assert not result.head_hunks
    assert result.verified_targets == result.changed_paths == (_FILE,)
    assert result.changes == 1 and result.tests_passed == 3
    raw = result.model_dump_json()
    assert "private" not in raw and "3 passed" not in raw
    assert VerificationEvidence.model_validate_json(raw) == result
    with pytest.raises(ValidationError):
        result.tests_passed = 0


@pytest.mark.parametrize("scenario", ["complete", "truncated", "new_command", "unconfirmed"])
def test_diff_locations_need_current_signed_edits_and_complete_git_reply(scenario: str) -> None:
    def execute(session: _Session) -> None:
        _edit(session)
        output = (
            f"[git_status]\n M {_FILE}\n M unrelated.py\n[git_diff]\n"
            f"diff --git a/{_FILE} b/{_FILE}\n--- a/{_FILE}\n+++ b/{_FILE}\n"
            "@@ -1,2 +1,3 @@\n context\n+private-value\u2028@@ -9 +989 @@\n next\n"
            "@@ -12 +13 @@\n-private\n+other\n@@ -15 +16,0 @@\n-removed\n"
            "diff --git a/unrelated.py b/unrelated.py\n@@ -0,0 +9 @@\n+unrelated"
        )
        if scenario == "truncated":
            output += "\n… [truncated]"
        reply = agent_tools._result(output)
        with patch.object(agent_tools, "call_read_batch", return_value=[reply]):
            extra: dict[str, object] = {"contentItems": []} if scenario == "unconfirmed" else {}
            _invoke_once(session, "git_diff", {"include_status": True}, **extra)
        if scenario == "new_command":
            command = dict(type="commandExecution", id="shell", status="inProgress")
            _event(session, "item/started", item=command)
            _event(session, "item/completed", item=dict(command, status="completed"))

    result = _run(execute)
    assert result
    expected = (f"{_FILE}:1-3", f"{_FILE}:13-13") if scenario == "complete" else ()
    assert result.head_hunks == expected
    assert "private" not in result.model_dump_json()
    assert VerificationEvidence.model_validate_json(result.model_dump_json()) == result


@pytest.mark.parametrize(
    "hints",
    [
        ("unrelated.py:1-2",),
        (f"{_FILE}:6-2",),
        (f"{_FILE}:1-2",) * 2,
        (f"{_FILE}:1-2\n+private",),
    ],
)
def test_diff_locations_reject_invalid_snapshot(hints: tuple[str, ...]) -> None:
    with pytest.raises(ValidationError):
        VerificationEvidence(changes=1, changed_paths=(_FILE,), diff_read=True, head_hunks=hints)


@pytest.mark.parametrize("kind", ["fileChange", "commandExecution"])
@pytest.mark.parametrize("again", [False, True])
def test_only_checks_after_changes_count(kind: str, again: bool) -> None:
    def execute(session: _Session) -> None:
        _verify(session)
        _edit(session, kind)
        if again:
            _verify(session)

    result = _run(execute)
    assert result and result.has_verified is again
    assert result.tests_passed == (3 if again else 0)
    assert result.changes == int(kind == "fileChange") and not result.changed_paths


@pytest.mark.parametrize("failure", [True, False])
def test_late_confirmation_does_not_restore_stale_verification(failure: bool) -> None:
    def execute(session: _Session) -> None:
        receive = session.receive

        def delayed(line: bytes) -> None:
            event = json.loads(line)
            if event.get("method") == "item/completed":
                with patch.object(session, "receive", receive):
                    _edit(session)
            receive(line)

        with patch.object(session, "receive", delayed):
            (_failure if failure else _verify)(session)

    result = _run(execute)
    assert result and result.changes == 1 and not result.has_verified
    assert result.is_confirmed and not result.has_test_failure


def test_replayed_patch_cannot_issue_evidence() -> None:
    def execute(session: _Session) -> None:
        _edit(session)
        _edit(session)

    with pytest.raises(MonitoringInterruptedError):
        _run(execute)


@pytest.mark.parametrize("confirmed", [True, False])
def test_git_status_cannot_substitute_for_confirmed_diff(confirmed: bool) -> None:
    def execute(session: _Session) -> None:
        _edit(session)
        reply = agent_tools._result(" M " + _FILE)
        with patch.object(agent_tools, "call_read_batch", return_value=[reply]):
            _invoke_once(session, "git_status", {})
            if not confirmed:
                _invoke_once(session, "git_diff", {}, contentItems=[])

    result = _run(execute)
    assert result and not result.diff_read
    assert result.changed_paths == ((_FILE,) if confirmed else ())


def test_failure_or_ambiguous_confirmation_cannot_be_masked_by_later_pass() -> None:
    def execute(session: _Session) -> None:
        _verify(session, contentItems=agent_tools._result("different")["contentItems"])
        _verify(session, success=False)
        reply = agent_tools._result("2 failed", "check_failed", 1)
        with patch.object(agent_tools, "call_tool", return_value=reply):
            _invoke_once(session, "run_tests", {"path": _FILE})
        _verify(session)

    result = _run(execute)
    assert result and not result.has_verified and not result.verified_targets
    assert result.failed == 3 and not result.is_confirmed and not result.has_test_failure


@pytest.mark.parametrize("combined", [True, False])
def test_only_confirmed_pytest_failure_in_current_revision_counts(combined: bool) -> None:
    result = _run(lambda session: _failure(session, combined=combined))
    assert result and result.is_confirmed and result.has_test_failure
    assert result.failed == 1 and not result.has_verified and not result.verified_targets
    assert "test_private" not in result.model_dump_json()

    def execute(session: _Session) -> None:
        _failure(session, combined=combined)
        _edit(session)

    stale = _run(execute)
    assert stale and stale.is_confirmed and not stale.has_test_failure and not stale.has_verified


@pytest.mark.parametrize(
    "overrides",
    [
        {"status": "completed"},
        {"success": True},
        {"error": "private"},
        {"contentItems": []},
        {"contentItems": agent_tools._result("other", "check_failed", 1)["contentItems"]},
    ],
)
def test_unconfirmed_failure_stays_unknown_after_later_results(
    overrides: dict[str, object],
) -> None:
    def execute(session: _Session) -> None:
        _failure(session, overrides=overrides)
        _edit(session)
        _verify(session)
        _failure(session)

    result = _run(execute)
    assert result and not result.is_confirmed and not result.has_test_failure
    assert not result.has_verified and not result.verified_targets


@pytest.mark.parametrize(
    ("summary", "code"),
    [
        ("", 1),
        ("1 failed", 1),
        ("1 failed\ntests/test_other.py::test_x", 1),
        ("1 failed\ntests/test_demo.py::test_other", 1),
        (f"2 failed\n{_NODE}", 1),
        (f"1 failed, 1 error\n{_NODE}", 1),
        (f"1 failed, 1 skipped\n{_NODE}", 1),
        (f"1 error\n{_NODE}", 1),
        (f"1 failed\n{_NODE}", 2),
        (f"1 failed\n{_NODE}", 0),
        (f"1 failed\n{_NODE}\n… [truncated]", 1),
    ],
)
def test_unknown_or_environment_error_never_justifies_repair(summary: str, code: int) -> None:
    result = _run(lambda session: _failure(session, summary, exit_code=code))
    assert result and not result.is_confirmed and not result.has_test_failure
    assert not result.has_verified


@pytest.mark.parametrize(
    "text",
    [
        f"{_NODE}: 2 passed, 1 skipped",
        "3 passed",
        f"{_NODE}: 0 passed",
        f"{_NODE}: 2 passed\n… [truncated]",
    ],
)
def test_incomplete_test_summary_fails(text: str) -> None:
    with patch.object(agent_tools, "call_tool", return_value=agent_tools._result(text)):
        result = _run(lambda session: _invoke_once(session, "run_tests", {"path": _NODE}))
    assert result and result.failed == 1 and not result.has_verified
    assert not result.is_confirmed and not result.has_test_failure


def test_combined_check_requires_complete_chain_and_covers_both_files() -> None:
    args: dict[str, object] = {"path": "demo.py", "tests": [_NODE, "tests\\test_more.py"]}
    summary = check_tools.format_python_checks(
        ["git diff --check OK (1)", "ruff OK: demo.py", "mypy OK: demo.py", "tests: 2 passed"]
    )
    for text in (summary, summary.splitlines()[-1], summary.replace("2 passed", "1 passed")):
        with patch.object(agent_tools, "call_tool", return_value=agent_tools._result(text)):
            result = _run(lambda session: _invoke_once(session, "verify_python", args))
        assert result and result.has_verified == (text == summary)
        if result.has_verified:
            assert result.verified_targets == (_FILE, "tests/test_more.py")


def test_no_model_claims_or_nonstandard_channels_can_issue_evidence() -> None:
    def claim(session: _Session) -> None:
        _event(session, "item/completed", item=dict(type="agentMessage", text="3 passed"))

    assert _run(claim, standard_tools=False) is None
    assert _run(claim) == VerificationEvidence()
    with collect_evidence() as stage:
        pass
    assert stage.snapshot() is None
    pending = _run(lambda session: _edit(session, complete=False))
    assert pending and pending.failed and not pending.has_verified and not pending.is_confirmed


def test_isolated_request_and_role_binding(tmp_path: Path) -> None:
    barrier = Barrier(2)

    def collect(index: int) -> VerificationEvidence | None:
        with request_context() as request_id, collect_evidence(_ROLE) as stage:
            with pytest.raises(ValueError):
                bind_evidence(request_id, Role.BACKEND_DEVELOPER, tmp_path)
            with request_context() as other, pytest.raises(ValueError):
                bind_evidence(other, _ROLE, tmp_path)
            turn = bind_evidence(request_id, _ROLE, tmp_path)
            assert turn
            barrier.wait(timeout=5)
            with pytest.raises(ValueError):
                bind_evidence(request_id, _ROLE, tmp_path)
            if index:
                turn.finished = True
        return stage.snapshot()

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(collect, [0, 1]))
    assert results == [VerificationEvidence(is_confirmed=False, failed=1), VerificationEvidence()]


@pytest.mark.parametrize("mode", ["frontend", "standalone", "discussion"])
def test_dispatch_binds_frontend_only_while_executing_the_right_step(
    cli: Mock, mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_development_settings().model_copy(update={"standard_tools": True})
    monkeypatch.setattr("backend.config._development", settings)
    observed = []

    def observe(*args: Any, **kwargs: Any) -> str:
        allowed = can_verify_frontend()
        role = kwargs["execution_role"]
        specs = agent_tools.tool_specs(True, role)[0]["tools"]
        assert isinstance(specs, list)
        assert any(item["name"] == "verify_frontend" for item in specs) is allowed
        if not allowed and role in (_FRONTEND, _ROLE):
            root = Path(__file__).resolve().parents[1]
            with patch.object(agent_tools, "_sandbox") as worker:
                reply = agent_tools.call_tool(
                    "codex", root, True, "verify_frontend", {}, guard=Mock()
                )
                assert decode_reply("verify_frontend", reply).error == "access_denied"
                worker.assert_not_called()
        observed.append((kwargs["phase"], allowed))
        return invoke_role(*args, **kwargs)

    expected: list[tuple[str | None, bool]] = [("document", False), ("breakdown", False)]
    if mode == "frontend":
        front_replies = (
            _decision("execution", _FRONTEND),
            json.dumps(_DOCUMENT),
            _development_plan({**_BACKEND_TASK, "role": _FRONTEND}),
            _completed("开发"),
            _defects(1),
            _completed("修复"),
            _PASSED,
            _AUDIT,
        )
        _set_replies(cli, *front_replies, *front_replies)
        expected.extend(
            [("task", True), ("test", True), ("repair", True), ("test", True), ("review", False)]
        )
    elif mode == "standalone":
        _set_replies(
            cli,
            _decision("execution", _ROLE),
            json.dumps(_DOCUMENT),
            _plan({**_BACKEND_TASK, "role": _ROLE}),
            _tested("独立验证"),
        )
        expected.append(("task", False))
    else:
        _set_replies(cli, _decision("discussion", _FRONTEND), "仅讨论")
        expected = [(None, False)]
    with (
        patch.object(role_dispatch, "invoke_role", observe),
        patch("workbench.models.codex_process.run_metered", side_effect=cli),
    ):
        if mode == "frontend":
            authorized = run_development(
                "修改岗位筛选页面并全量验证", execute=True, verify_frontend=True
            )
            assert authorized.status == "routed" and authorized.request_id and observed == expected
            task = get_development_task(authorized.request_id)
            assert task and "verify_frontend" not in task.model_dump_json()
            observed.clear()
            expected = [(phase, False) for phase, _ in expected]
            result = run_development("修改岗位筛选页面，仅运行指定用例", execute=True)
            assert result.request_id != authorized.request_id
        else:
            result = run_development(
                ChatRequest(text="岗位筛选页面"),
                execute=mode != "discussion",
                verify_frontend=mode == "standalone",
            )
    assert result.status == "routed" and observed == expected
    assert not can_verify_frontend()


def test_frontend_scope_requires_current_authorized_role_and_cases() -> None:
    front = {**_BACKEND_TASK, "role": _FRONTEND.value, "case_ids": [1, 3]}
    test = {**_BACKEND_TASK, "role": _ROLE.value, "dependsOn": [1, 2]}
    plan = TaskBreakdown.model_validate_json(
        _plan(
            front,
            {**_BACKEND_TASK, "case_ids": [2]},
            {**test, "case_ids": [2]},
            {**test, "title": "前端验收", "case_ids": [1, 3]},
        )
    )
    assert [covers_frontend(plan, i) for i in plan.task_order] == [True, False, False, True]
    assert not covers_frontend(None, 1) and not covers_frontend(plan, None)
    assert not covers_frontend(
        TaskBreakdown.model_validate_json(_plan({**test, "dependsOn": []})), 1
    )
    with collect_evidence(_FRONTEND, frontend=True):
        assert not can_verify_frontend()
    with request_context():
        for role in (None, _BACKEND, Role.PROJECT_MANAGER, Role.CODE_REVIEWER):
            with collect_evidence(role, frontend=True):
                assert not can_verify_frontend()
        for role in (_FRONTEND, _ROLE):
            with collect_evidence(role):
                assert not can_verify_frontend()
            with collect_evidence(role, frontend=True):
                assert can_verify_frontend()
                with request_context():
                    assert not can_verify_frontend()
                with patch("workbench.models.codex_workspace.in_evaluation", return_value=True):
                    assert not can_verify_frontend()
                with patch.object(swe_driver, "fork_enabled", return_value=True):
                    assert not can_verify_frontend()
            assert not can_verify_frontend()


def test_frontend_receipt_never_replaces_backend_test_evidence() -> None:
    assert "frontend_passed" not in VerificationEvidence().model_dump()
    proof = _run(_verify_frontend, role=_FRONTEND, frontend=True)
    assert proof and proof.frontend_passed and proof.is_confirmed
    assert not proof.has_verified and not proof.tests_passed and not proof.verified_targets
    check_verification(proof, _FRONTEND, None, _REPORT)
    with pytest.raises(ValueError, match="后端"):
        check_verification(proof, _BACKEND, None, _REPORT)

    def combined(session: _Session) -> None:
        _verify_frontend(session)
        _verify(session)

    mixed = _run(combined, frontend=True)
    assert mixed and mixed.frontend_passed and mixed.has_verified and mixed.tests_passed == 3

    def failed_python(session: _Session) -> None:
        _failure(session)
        _verify_frontend(session)

    unresolved = _run(failed_python, frontend=True)
    assert unresolved and unresolved.has_test_failure and unresolved.failed == 1
    assert not unresolved.has_verified and not unresolved.verified_targets


@pytest.mark.parametrize("scenario", ["error", "tamper", "fileChange", "commandExecution"])
def test_frontend_must_have_a_current_confirmed_success(scenario: str) -> None:
    def execute(session: _Session) -> None:
        if scenario == "error":
            _verify_frontend(session, failed=True)
            _verify_frontend(session)
        elif scenario == "tamper":
            _verify_frontend(session, tampered=True)
        else:
            receive = session.receive

            def delayed(line: bytes) -> None:
                if json.loads(line).get("method") == "item/completed":
                    with patch.object(session, "receive", receive):
                        _edit(session, scenario)
                receive(line)

            with patch.object(session, "receive", delayed):
                _verify_frontend(session)

    proof = _run(execute, role=_FRONTEND, frontend=True)
    assert proof and not proof.frontend_passed
    assert proof.is_confirmed == (scenario != "tamper")
    with pytest.raises(ValueError):
        check_verification(proof, _FRONTEND, None, _REPORT)


@pytest.mark.parametrize(
    "fields",
    [
        dict(frontend_passed=True, failed=1),
        dict(frontend_passed=True, is_confirmed=False),
        dict(tests_passed=1),
        dict(tests_passed=1, verified_targets=(_NODE,)),
        dict(tests_passed=1, verified_targets=("tests/test_swe_hidden.py",)),
        dict(tests_passed=1, verified_targets=(_FILE,), failed=1),
        dict(tests_passed=1, verified_targets=(_FILE,), is_confirmed=False),
        dict(has_test_failure=True),
        dict(has_test_failure=True, failed=1, is_confirmed=False),
        dict(changes=1, changed_paths=("../private.py",)),
        dict(changes=1, changed_paths=("backend/config/settings.json",)),
        dict(changed_paths=(_FILE,)),
        dict(command="private"),
    ],
)
def test_reject_fabricated_persisted_fields(fields: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        VerificationEvidence.model_validate(fields)


@pytest.mark.parametrize("case", ["complete", "missing", "tampered", "stale", "manifest"])
def test_review_requires_signed_pages_and_current_full_digest(case: str) -> None:
    from workbench.tools.execution_evidence import _Turn

    root = Path.cwd()
    diff = (
        f"diff --git a/{_FILE} b/{_FILE}\n@@ -1 +1,102 @@\n pass\n" + ("+" + "a" * 93 + "\n") * 102
    )
    status = f" M {_FILE}"
    turn = _Turn(root, Role.CODE_REVIEWER)
    recheck_calls: list[list[tuple[str, object]]] = []

    def read(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "git_status":
            return agent_tools._result(status, name=name)
        try:
            return agent_tools._result(check_tools.git_diff(root, **args), name=name)
        except ToolError as error:
            return agent_tools._result(error.detail, error.code, name=name)

    def sign(key: str, name: str, args: dict[str, Any], reply: dict[str, Any]) -> None:
        turn.record(key, name, args, reply)
        acknowledged = reply if case != "tampered" or key != "1" else agent_tools._result("changed")
        turn.confirm(
            dict(id=key, status="completed" if reply["success"] else "failed", **acknowledged)
        )

    def recheck(calls: list[tuple[str, object]]) -> Iterator[ToolBody]:
        nonlocal status
        recheck_calls.append(calls)
        for name, args in calls:
            assert isinstance(args, dict)
            yield decode_reply(name, read(name, args))
        if case == "manifest" and len(recheck_calls) == 1:
            status += "\n M tests/test_other.py"

    with (
        patch.object(check_tools, "require_source"),
        patch.object(check_tools, "_git", return_value=_FILE),
        patch.object(check_tools, "_diff", return_value=diff) as raw,
    ):
        sign("status", "git_status", {}, read("git_status", {}))
        args: dict[str, Any] = {"path": _FILE, "page_start": 0}
        for i in range(5):
            reply = read("git_diff", args)
            page = check_tools.parse_diff_page(decode_reply("git_diff", reply).text)
            assert page is not None
            if case != "missing" or i != 1:
                sign(str(i), "git_diff", args, reply)
            if page.end == page.total:
                break
            args = dict(path=_FILE, page_start=page.end, page_digest=page.digest)
        assert page is not None and page.end == page.total and i >= 2
        if case == "stale":
            raw.return_value = diff.replace(" pass\n", " changed\n")
        turn.finish(recheck)

    proof = turn.snapshot()
    assert bool(proof.review_complete) is (case == "complete")
    assert proof.is_confirmed is (case != "tampered")
    if case in ("complete", "manifest"):
        assert [name for name, _ in recheck_calls[0]] == ["git_status", "git_diff"]
        assert recheck_calls[1:] == [[("git_status", {})]]
