"""动态工具从注册到隔离执行的边界。"""

import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from core.development.agent_tools import _execute, _result, call_tool, tool_specs
from core.development.tool_scope import ToolError, list_sources, source_scope
from core.logger.tool_names import TOOL_SUBTYPES


def _contents(result: dict[str, Any]) -> dict[str, Any]:
    (block,) = result["contentItems"]
    assert block["type"] == "inputText"
    data: dict[str, Any] = json.loads(block["text"])
    assert result["success"] is (data["status"] != "error")
    return data


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "sample.py").write_text("class Visible:\n    pass\n", encoding="utf8")
    return tmp_path


def test_redaction_before_reading_or_truncating(repo: Path) -> None:
    marker = "-----BEGIN " + "PRIVATE KEY-----"
    value = marker + "\nFAKE_VALUE\n"
    assert "FAKE_VALUE" not in str(_result("+ " + value))
    assert "FAKE_VALUE" not in str(_result('8: EXAMPLE_API_KEY = "FAKE_VALUE"'))
    (repo / "fixture.txt").write_text(value, encoding="utf8")
    response = _execute(repo, False, "read_lines", dict(path="fixture.txt", start=2, end=2))
    assert _contents(response)["error"] == "access_denied"


def test_tools_available_only_with_their_contract() -> None:
    for can_write in (False, True):
        namespace: dict[str, Any] = tool_specs(can_write)[0]
        assert namespace["name"] == "jobpilot" and namespace["type"] == "namespace"
        expected = set(TOOL_SUBTYPES)
        if not can_write:
            expected -= {"run_tests", "run_lint", "type_check"}
        assert {t["name"] for t in namespace["tools"]} == expected
        for tool in namespace["tools"]:
            schema = tool["inputSchema"]
            assert "root" not in schema["properties"]
            assert not schema["additionalProperties"]


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("run_tests", {"path": "tests/test_demo.py"}),
        ("run_lint", {"path": "sample.py"}),
        ("type_check", {"path": "sample.py"}),
        ("shell", {}),
        ("read_file", {"path": "sample.py", "root": "outside"}),
        ("read_lines", {"path": "sample.py", "start": True, "end": 4}),
        ("search_code", {"query": "a" * 513}),
    ],
)
def test_denied_requests_never_start_sandbox(
    repo: Path, name: str, args: dict[str, object]
) -> None:
    with patch("subprocess.run") as process:
        error = _contents(call_tool("codex", repo, False, name, args))
        assert error["error"] in ("access_denied", "invalid_arguments")
        process.assert_not_called()


def test_pinned_worker_profile_and_no_leaked_arguments(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "fake")
    with patch("subprocess.run") as run:
        run.return_value.stdout = json.dumps(_execute(repo, True, "shell", {})).encode()
        for tool, path, profile in (
            ("read_file", "sample.py", ":read-only"),
            ("run_tests", "tests/test_private.py", ":workspace"),
        ):
            call_tool("codex", repo, True, tool, {"path": path})
            cmd = run.call_args.args[0]
            assert cmd[1] == "sandbox" and cmd[cmd.index("-P") + 1] == profile
            assert "sandbox_workspace_write.network_access=false" in cmd
            assert path not in str(cmd) and run.call_args.kwargs["cwd"] == repo
            assert "OPENAI_API_KEY" not in run.call_args.kwargs["env"]
        run.side_effect = subprocess.TimeoutExpired("private", 1)
        assert _contents(call_tool("codex", repo, True, "git_status", {}))["error"] == "timeout"


def test_tool_scope_redaction_no_match_and_change(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def read(path: str) -> dict[str, Any]:
        return _contents(_execute(repo, False, "read_file", {"path": path}))

    assert _contents(_execute(repo, False, "check_path", {"path": "sample.py"}))["status"] == "ok"
    assert (
        _contents(_execute(repo, False, "search_code", {"query": "completely absent"}))["status"]
        == "empty"
    )
    assert read("missing.py")["error"] == "not_found"
    for path in (
        "../outside.py",
        "C:/outside.py",
        ".env",
        "output/x.txt",
        "core/monitor/swe_checks.py",
        "backend/config/settings.json",
        ".git/HEAD",
    ):
        assert read(path)["error"] == "invalid_path"
    (repo / "other.txt").write_text("password = 'fake-value'\n" + "a" * 5000, encoding="utf8")
    data = read("other.txt")
    assert data["truncated"] and len(data["text"]) == 4000 and "fake-value" not in data["text"]
    with source_scope():
        assert "sample.py" in list_sources(repo)
        (repo / "link.py").hardlink_to(repo / "sample.py")
        assert read("sample.py")["error"] == "not_found"
    monkeypatch.setenv("GIT_DIR", str(repo))
    with pytest.raises(ToolError):
        list_sources(repo)
