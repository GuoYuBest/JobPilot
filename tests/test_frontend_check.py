"""离线复核工作台前端工具入口、分步沙箱和宿主签收。"""

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest

from backend.config import DevelopmentLogSettings
from workbench.agents import Role
from workbench.logger import configure_llm_logging, log_event, request_context, shutdown_llm_logging
from workbench.models.role_contract import build_role_contract
from workbench.tools import agent_tools as tools
from workbench.tools import frontend_check
from workbench.tools.execution_evidence import collect_evidence
from workbench.tools.tool_cache import tool_session
from workbench.tools.tool_reply import decode_reply
from workbench.tools.tool_scope import ToolError

_ROOT = Path(__file__).resolve().parents[1]
_NAME = "verify_frontend"
_ROLE = Role.FRONTEND_DEVELOPER
_SUMMARY = {
    "tests": "Node OK: 2 files, 7 passed",
    "types": "tsc OK",
    "build": "Vite OK: 3 assets, 600 bytes, sha256=" + "b" * 64,
}


@pytest.fixture
def tracked(tmp_path: Path) -> Iterator[None]:
    configure_llm_logging(DevelopmentLogSettings(directory=tmp_path))
    try:
        with request_context(), tool_session(), collect_evidence(_ROLE, frontend=True):
            log_event("request.started", "模拟前端验证")
            yield
    finally:
        shutdown_llm_logging()


def _invoke(args: object, guard: Mock | None) -> dict[str, object]:
    return tools.call_tool("codex", _ROOT, True, _NAME, args, guard=guard)


def _specs(role: Role | None, write: bool = True) -> list[dict[str, Any]]:
    entries = tools.tool_specs(write, role)[0]["tools"]
    assert isinstance(entries, list)
    return [item for item in entries if item["name"] == _NAME]


def test_frontend_permission_and_empty_contract(tracked: None, tmp_path: Path) -> None:
    [spec] = _specs(_ROLE)
    assert spec["deferLoading"] and not spec["inputSchema"]["properties"]
    assert spec["inputSchema"]["additionalProperties"] is False
    assert not _specs(None) and not _specs(_ROLE, False)
    assert not any(_specs(role) for role in Role if role is not _ROLE)
    rules, _ = build_role_contract(
        _ROLE,
        "task",
        can_write=True,
        standard_tools=True,
        fork=False,
        warm=False,
        single_development=True,
    )
    assert "verify_frontend()" in rules and "--test-isolation=none" not in rules
    with patch.object(tools, "_sandbox") as worker:
        bad_args: tuple[object, ...] = (
            None,
            [],
            {"path": "."},
            {"step": "build"},
            {"command": "private-value"},
        )
        for args in bad_args:
            assert decode_reply(_NAME, _invoke(args, Mock())).error == "invalid_arguments"
        assert decode_reply(_NAME, _invoke({}, None)).error == "access_denied"
        with collect_evidence(Role.TEST_ENGINEER):
            assert decode_reply(_NAME, _invoke({}, Mock())).error == "access_denied"
        with request_context():
            assert not _specs(_ROLE)
            assert decode_reply(_NAME, _invoke({}, Mock())).error == "access_denied"
        for root, write in ((tmp_path, True), (_ROOT, False)):
            reply = tools.call_tool("codex", root, write, _NAME, {}, guard=Mock())
            assert decode_reply(_NAME, reply).error == "access_denied"
        worker.assert_not_called()


def _ok(step: str, marker: str = "a") -> dict[str, object]:
    return tools._result(_SUMMARY[step] + "\nsource=" + marker * 64)


def test_frontend_steps_use_private_parameters_and_one_revision(tracked: None) -> None:
    seen = []
    guard = Mock()

    def worker(executable: str, root: Path, verify: bool, jobs: list[dict[str, Any]]) -> object:
        assert verify and executable == "codex" and root == _ROOT
        [job] = jobs
        assert job["arguments"] == {} and job["name"] == _NAME
        seen.append(job["frontend_step"])
        # 跑实际 StructuredTool 绑定，只有最内层检查替换为模拟结果。
        return tools._run_jobs(root, verify, jobs)

    def stub(root: Path, *, step: str) -> str:
        assert root == _ROOT
        return _SUMMARY[step] + "\nsource=" + "a" * 64

    stub.__name__ = _NAME
    registry = {
        stub if fn is frontend_check.verify_frontend else fn: desc
        for fn, desc in tools._TOOLS.items()
    }
    with (
        patch.object(tools, "_sandbox", side_effect=worker),
        patch.object(tools, "verify_frontend", stub),
        patch.object(tools, "_TOOLS", registry),
    ):
        body = decode_reply(_NAME, _invoke({}, guard))
    assert body.text == "\n".join(_SUMMARY.values())
    assert seen == list(_SUMMARY) and guard.call_count == 6


@pytest.mark.parametrize("step", _SUMMARY)
def test_frontend_stops_at_first_failure(tracked: None, step: str) -> None:
    replies = [[{"reply": _ok(s)}] for s in _SUMMARY]
    index = list(_SUMMARY).index(step)
    replies[index] = [{"reply": tools._result("private-failure", "check_failed", 1)}]
    with patch.object(tools, "_sandbox", side_effect=replies) as worker:
        body = decode_reply(_NAME, _invoke({}, Mock()))
    assert body.error == "check_failed" and body.exit_code == 1
    assert worker.call_count == index + 1
    assert step in body.text and "private-" not in body.text


def test_frontend_does_not_continue_on_cancellation_or_changed_inputs(tracked: None) -> None:
    with patch.object(tools, "_sandbox", return_value=[{"reply": _ok("tests")}]) as worker:
        with pytest.raises(RuntimeError, match="cancel"):
            _invoke({}, Mock(side_effect=[None, RuntimeError("cancel")]))
        assert worker.call_count == 1
    replies = [[{"reply": _ok("tests")}], [{"reply": _ok("types", "b")}]]
    with patch.object(tools, "_sandbox", side_effect=replies) as worker:
        body = decode_reply(_NAME, _invoke({}, Mock()))
    assert body.error == "internal_error" and worker.call_count == 2


def test_frontend_rejects_partial_or_forged_success() -> None:
    valid = "\n".join(_SUMMARY.values())
    for text in (
        "",
        _SUMMARY["tests"],
        valid + "\nprivate",
        valid.replace("7 passed", "1 passed"),
        valid.replace("3 assets", "1 assets"),
        valid.replace("600 bytes", "1 bytes"),
        valid.replace("tsc OK", "tsc skipped"),
        valid[:-1],
    ):
        with pytest.raises(ValueError):
            decode_reply(_NAME, tools._result(text))
    with pytest.raises(ValueError):
        decode_reply(_NAME, _ok("tests"), frontend_step="build")


def test_frontend_input_fingerprint_and_unexpected_config(tmp_path: Path) -> None:
    frontend = tmp_path / "frontend"
    frontend.mkdir()
    src = frontend / "src"
    src.mkdir()
    path = src / "example.ts"
    path.write_text("first")
    original = frontend_check._check_tree(frontend)
    (frontend / "dist").mkdir()
    assert frontend_check._check_tree(frontend) == original
    nested = src / "frontend"
    nested.mkdir()
    before = frontend_check._check_tree(frontend)
    (nested / "dist").mkdir()
    assert frontend_check._check_tree(frontend) != before
    original = frontend_check._check_tree(frontend)
    path.write_text("other")
    assert frontend_check._check_tree(frontend) != original
    for name in (".env.local", "vite.config.ts", "postcss.config.js", "public"):
        config = frontend / name
        config.touch()
        with pytest.raises(ToolError, match="unsupported_file"):
            frontend_check._check_project(frontend)
        config.unlink()
    (src / "linked.ts").hardlink_to(path)
    with pytest.raises(ToolError, match="invalid_path"):
        frontend_check._check_tree(frontend)
