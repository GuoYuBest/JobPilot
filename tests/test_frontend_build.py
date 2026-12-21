"""固定构建进程、双端退出、超时回收与回执边界。"""

import os
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from workbench.tools import frontend_build as build
from workbench.tools.tool_scope import ToolError

_OK = b"Vite OK: 2 assets, 30 bytes, sha256=" + b"a" * 64


@pytest.fixture
def frontend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(build, "_WINDOWS", True)
    monkeypatch.setattr(os, "set_blocking", MagicMock())
    root = tmp_path / "workbench/monitor/frontend"
    binary = root / "node_modules/@esbuild/win32-x64/esbuild.exe"
    binary.parent.mkdir(parents=True)
    binary.touch()
    script = Path(__file__).resolve().parents[1] / "workbench/monitor/frontend/verify-build.ts"
    (root / script.name).write_bytes(
        script.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    )
    (tmp_path / "node.exe").touch()
    return root


def _process(code: int = 0) -> MagicMock:
    child = MagicMock()
    child.__enter__.return_value = child
    child.poll.return_value = code
    child.wait.return_value = code
    child.stderr.read.return_value = _OK
    return child


def test_windows_service_pipes(frontend: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("NODE_OPTIONS", "NODE_PATH", "ESBUILD_BINARY_PATH", "VITE_SAMPLE"):
        monkeypatch.setenv(key, "injected")
    node = frontend.parents[2] / "node.exe"
    service, child = _process(), _process()
    with patch.object(subprocess, "Popen", side_effect=[service, child]) as popen:
        assert build.build_frontend(frontend, node) == _OK.decode()
    start, run = popen.call_args_list
    assert start.args[0] == [
        frontend / "node_modules/@esbuild/win32-x64/esbuild.exe",
        "--service=0.27.7",
        "--ping",
    ]
    assert run.args[0] == [node, "--experimental-strip-types", frontend / "verify-build.ts"]
    for call in (start, run):
        assert call.kwargs["cwd"] == frontend
        assert "injected" not in call.kwargs["env"].values()
        assert not Path(call.kwargs["env"]["TMP"]).exists()
        assert not call.kwargs.get("shell")
    assert run.kwargs["stdin"] is service.stdout
    assert run.kwargs["stdout"] is service.stdin
    service.stdout.close.assert_called_once()
    service.stdin.close.assert_called_once()
    for process in (service, child):
        process.kill.assert_not_called()
        process.wait.assert_called_once()


@pytest.mark.parametrize(("service_code", "node_code"), [(0, 1), (7, 0)])
def test_nonzero_exit_rejects_success_report(
    frontend: Path, service_code: int, node_code: int
) -> None:
    with (
        patch.object(
            subprocess, "Popen", side_effect=[_process(service_code), _process(node_code)]
        ),
        pytest.raises(ToolError, match="check_failed") as error,
    ):
        build.build_frontend(frontend, frontend.parents[2] / "node.exe")
    assert error.value.exit_code == (node_code or service_code)
    assert "Vite OK" not in error.value.detail


@pytest.mark.parametrize("stage", ["start", "node", "service"])
def test_incomplete_build_stops_remaining_processes(frontend: Path, stage: str) -> None:
    service, child = _process(), _process()
    service.poll.return_value = None
    if stage == "node":
        child.poll.return_value = None
    hung = child if stage == "node" else service
    hung.wait.side_effect = subprocess.TimeoutExpired("sensitive", 45)
    with (
        patch.object(
            subprocess,
            "Popen",
            side_effect=[service, OSError("sensitive") if stage == "start" else child],
        ),
        pytest.raises(ToolError) as error,
    ):
        build.build_frontend(frontend, frontend.parents[2] / "node.exe")
    assert error.value.code == ("unavailable" if stage == "start" else "timeout")
    assert not error.value.detail
    service.kill.assert_called_once()
    if stage == "node":
        child.kill.assert_called_once()


@pytest.mark.parametrize(
    "report",
    [b"", _OK + b"\nprivate", _OK[:-1], _OK.replace(b"2 assets", b"1 assets"), b"\xff" * 256],
)
def test_invalid_report_is_not_relayed(frontend: Path, report: bytes) -> None:
    child = _process()
    child.stderr.read.return_value = report
    with (
        patch.object(subprocess, "Popen", side_effect=[_process(), child]),
        pytest.raises(ToolError, match="internal_error") as error,
    ):
        build.build_frontend(frontend, frontend.parents[2] / "node.exe")
    assert not error.value.detail


def test_missing_binary_rejected_before_launch(frontend: Path) -> None:
    (frontend / "node_modules/@esbuild/win32-x64/esbuild.exe").unlink()
    with patch.object(subprocess, "Popen") as popen, pytest.raises(ToolError, match="unavailable"):
        build.build_frontend(frontend, frontend.parents[2] / "node.exe")
    popen.assert_not_called()


def test_modified_build_script_rejected_before_launch(frontend: Path) -> None:
    (frontend / "verify-build.ts").write_text("process.exit(0)", encoding="utf-8")
    with patch.object(subprocess, "Popen") as popen, pytest.raises(ToolError, match="unavailable"):
        build.build_frontend(frontend, frontend.parents[2] / "node.exe")
    popen.assert_not_called()


def test_other_platforms_use_vite_directly(frontend: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(build, "_WINDOWS", False)
    node = frontend.parents[2] / "node"
    node.touch()
    with patch.object(subprocess, "Popen", return_value=_process()) as popen:
        assert build.build_frontend(frontend, node) == _OK.decode()
    popen.assert_called_once()
    assert popen.call_args.args[0][0] == node
    assert popen.call_args.kwargs["stdin"] == subprocess.DEVNULL
    assert popen.call_args.kwargs["stdout"] == subprocess.DEVNULL
