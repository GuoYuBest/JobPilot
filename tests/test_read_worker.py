"""用固定的虚构子进程覆盖只读会话协议，不依赖 Codex 或真实模型。"""

import subprocess
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import copy_context
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from workbench.tools import agent_tools, read_worker, tool_cache

_ECHO = """
import sys
for line in sys.stdin.buffer:
    sys.stdout.buffer.write(line)
    sys.stdout.buffer.flush()
"""


@contextmanager
def _simulate(script: str = _ECHO) -> Iterator[list[subprocess.Popen[bytes]]]:
    children: list[subprocess.Popen[bytes]] = []
    popen = subprocess.Popen

    def launch(command: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        assert command[1:6] == ["sandbox", "-C", str(kwargs["cwd"]), "-P", ":read-only"]
        assert command[-1] == "read-stream"
        assert kwargs["stderr"] == subprocess.DEVNULL
        child = popen([sys.executable, "-IB", "-X", "utf8", "-c", script], **kwargs)
        children.append(child)
        return child

    with patch.object(subprocess, "Popen", side_effect=launch):
        yield children
    for child in children:
        assert child.poll() is not None
        assert child.stdin and child.stdin.closed
        assert child.stdout and child.stdout.closed


def _send(root: Path, payload: bytes = b"[]") -> bytes | None:
    command = read_worker.sandbox_command("codex", root, False)
    return read_worker.exchange(command, root, {"FAKE": "1"}, payload)


def test_lazy_reuse_nested_sessions_and_stale_context(tmp_path: Path) -> None:
    with _simulate() as children:
        assert _send(tmp_path) is None
        with read_worker.worker_session():
            assert not children
            original = '[{"text":"示例","text":"保留重复字段"}]'.encode()
            assert _send(tmp_path, original) == original
            with read_worker.worker_session():
                assert _send(tmp_path) == b"[]"
                stale = copy_context()
            assert children[1].returncode == 0
            with pytest.raises(OSError):
                stale.run(_send, tmp_path)
            large = b'["' + b"a" * (1024 * 1024 - 4) + b'"]'
            assert _send(tmp_path, large) == large
            assert len(children) == 2 and children[0].poll() is None
        assert children[0].returncode == 0
        assert _send(tmp_path) is None


@pytest.mark.parametrize("change", ["executable", "env", "cwd", "verify", "bootstrap"])
def test_reject_identity_change(tmp_path: Path, change: str) -> None:
    with _simulate() as children, read_worker.worker_session():
        root = tmp_path
        env = {"FAKE": "1"}
        command = read_worker.sandbox_command("codex", root, False)
        assert read_worker.exchange(command, root, env, b"[]") == b"[]"
        if change == "env":
            env["FAKE"] = "2"
        elif change == "executable":
            command[0] = "another"
        elif change == "cwd":
            root = root / "other"
            command = read_worker.sandbox_command("codex", root, False)
        elif change == "verify":
            command = read_worker.sandbox_command("codex", root, True)
        else:
            command[-3] = "different"
        with pytest.raises(ValueError):
            read_worker.exchange(command, root, env, b"[]")
        with pytest.raises(OSError):
            _send(tmp_path)
        assert len(children) == 1 and children[0].poll() is not None


def test_invalid_first_request_fails_without_launch(tmp_path: Path) -> None:
    with _simulate() as children:
        verify = read_worker.sandbox_command("codex", tmp_path, True)
        with read_worker.worker_session(), pytest.raises(ValueError):
            read_worker.exchange(verify, tmp_path, {}, b"[]")
        for payload in [b"[]\n[]", b"[\r]", b"{}", b"[" + b" " * (1024 * 1024) + b"]"]:
            with read_worker.worker_session():
                with pytest.raises(ValueError):
                    _send(tmp_path, payload)
                with pytest.raises(OSError):
                    _send(tmp_path)
        assert not children


def test_failed_launch_stops_session(tmp_path: Path) -> None:
    with (
        patch.object(subprocess, "Popen", side_effect=OSError) as launch,
        read_worker.worker_session(),
    ):
        for _ in range(2):
            with pytest.raises(OSError):
                _send(tmp_path)
        launch.assert_called_once()


def test_invalid_business_response_stops_tool_session(tmp_path: Path) -> None:
    # 传输层帧有效，但 echo 回来的原请求不符合业务回执契约。
    jobs = [{"name": "read_batch", "arguments": {"items": ["sample.py:1-2"]}}]
    with _simulate() as children, tool_cache.tool_session(), patch.object(subprocess, "run") as run:
        for code in ("internal_error", "unavailable"):
            results = agent_tools._sandbox("codex", tmp_path, False, jobs)
            assert results == [{"reply": agent_tools._result(error=code)}]
        run.assert_not_called()
        assert len(children) == 1 and children[0].poll() is not None


def test_copied_contexts_cannot_consume_each_others_replies(tmp_path: Path) -> None:
    with (
        _simulate() as children,
        read_worker.worker_session(),
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        values = [f"[{i}]".encode() for i in range(6)]
        pending = [pool.submit(copy_context().run, _send, tmp_path, value) for value in values]
        assert [future.result() for future in pending] == values
        assert len(children) == 1


@pytest.mark.parametrize(
    "reply",
    [
        "b'bad\\n'",
        "b'[\"stale\",[]]\\n'",
        "line + line",
        "line[:-1] + b'\\r\\n'",
        "line[:-4] + b'{}]\\n'",
        "line[:-4] + b'[' + b' ' * (2 * 1024 * 1024) + b']]\\n'",
    ],
)
def test_reject_wrong_framing_and_oversize(tmp_path: Path, reply: str) -> None:
    with _simulate(_ECHO.replace("write(line)", f"write({reply})")) as children:
        with read_worker.worker_session():
            with pytest.raises(ValueError):
                _send(tmp_path)
            with pytest.raises(OSError):
                _send(tmp_path)
        assert len(children) == 1


def test_abrupt_exit(tmp_path: Path) -> None:
    with _simulate("import sys; sys.exit(1)") as children, read_worker.worker_session():
        with pytest.raises(OSError):
            _send(tmp_path)
        with pytest.raises(OSError):
            _send(tmp_path)
        assert len(children) == 1


@pytest.mark.parametrize("payload_size", [0, 512 * 1024])
def test_deadline_during_blocked_read_or_write(tmp_path: Path, payload_size: int) -> None:
    with (
        _simulate("import time; time.sleep(5)") as children,
        patch.object(read_worker, "_TIMEOUT_SECONDS", 0.2),
        read_worker.worker_session(),
    ):
        with pytest.raises(subprocess.TimeoutExpired):
            _send(tmp_path, b'["' + b"x" * payload_size + b'"]')
        assert children[0].poll() is not None
        with pytest.raises(OSError):
            _send(tmp_path)
        assert len(children) == 1
