"""模拟 App Server 收包和已校验的沙箱回执，不启动模型、CLI 或检查子进程。"""

import json
import subprocess
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from test_development import (
    _BACKEND_TASK,
    _CASES,
    _DOCUMENT,
    _completed,
    _decision,
    _development_plan,
    _plan,
)
from test_development import cli as cli

from workbench.agents import Role
from workbench.logger import request_context
from workbench.models import swe_driver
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
)
from workbench.workflow.intent import ExecutionReport
from workbench.workflow.intent.dispatch import DispatchRun
from workbench.workflow.intent.intent_recognition import IntentDecision
from workbench.workflow.intent.task_state import (
    check_verification,
    covers_frontend,
)
from workbench.workflow.intent.work_plan import RequirementAnalysis, TaskBreakdown
from workbench.workflow.task_store import DevelopmentTask, TaskSession, read_task_snapshot

_FILE = "tests/test_demo.py"
_NODE = _FILE + "::test_private"
_SOURCE = "backend/jobs/job_store.py"
_ROLE = Role.TEST_ENGINEER
_BACKEND = Role.BACKEND_DEVELOPER
_FRONTEND = Role.FRONTEND_DEVELOPER
_DIFF = f"git diff --check OK (1). {check_tools._SCOPE}"
_MYPY = f"{_FILE}:3 [assignment]"
_REPORT = ExecutionReport.model_validate_json(_completed("完成"))


def test_archived_task_detail_keeps_signed_preflight_without_test_receipt(tmp_path: Path) -> None:
    proof = VerificationEvidence(tests_passed=1, verified_targets=(_FILE,))
    run = DispatchRun(
        role=_BACKEND,
        phase="task",
        task_id=1,
        model=None,
        effort=None,
        escalated=False,
        context_chars=None,
        reused_reads=None,
        eligible_reads=None,
        standard_tools=True,
        proof=proof.model_copy(update={"preflight_verified": True}),
    )
    req = "a" * 32
    session = TaskSession(DevelopmentTask(request_id=req, request=ChatRequest(text="旧任务")))
    document = {
        **_DOCUMENT,
        "acceptance": [{**_CASES[0], "requires_preflight": True}, *_CASES[1:]],
    }
    session.save(
        status="unconfirmed",
        stop_reason="invalid_receipt",
        decision=IntentDecision.model_validate_json(_decision("execution", _BACKEND)),
        document=RequirementAnalysis.model_validate_json(json.dumps(document)).to_document(),
        breakdown=TaskBreakdown.model_validate_json(_development_plan(_BACKEND_TASK)),
        reports=(_REPORT,),
        dispatch_runs=(
            run,
            run.model_copy(update={"role": _ROLE, "phase": "test", "task_id": 2, "proof": proof}),
        ),
    )
    task = read_task_snapshot(req)
    assert task and task.state.receipt_runs() == ()
    assert task.state.missing_preflight_ids() == (1,)
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1:8765") as client:
        response = client.get(f"/api/tasks/{req}", headers={"Sec-Fetch-Site": "same-origin"})

    assert response.status_code == 200
    detail = response.json()
    assert detail["preflight_checks"] == [{"task_id": 1, "verified": True}]
    assert [receipt["kind"] for receipt in detail["receipts"]] == ["development"]
    assert detail["actions"] == []
    assert read_task_snapshot(req) == task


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
