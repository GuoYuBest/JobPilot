"""用模拟时钟和本地 Python 进程检查执行监测，不启动真实 Codex。"""

import logging
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from time import monotonic
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from workbench.agents import Role
from workbench.logger import log_event, request_context
from workbench.logger.codex_events import CodexEvents
from workbench.models.execution_monitor import run_execution

_ROLE = Role.BACKEND_DEVELOPER


def _simulate_stream(chunks: Sequence[tuple[int, bytes | None]]) -> MagicMock:
    """模拟绝对秒数、stdout 和退出状态，最后一次读取后进程正常退出。"""
    child = MagicMock()
    child.__enter__.return_value = child
    child.returncode = None
    child.poll.side_effect = lambda: child.returncode
    child.stdin.closed = False
    child.stdin.write.side_effect = len
    child.stdin.close.side_effect = lambda: setattr(child.stdin, "closed", True)
    clock = 0
    pending = iter(chunks)

    def read(size: int) -> bytes | None:
        nonlocal clock
        clock, data = next(pending, (clock, None))
        if data == b"":
            child.returncode = 0
        return data

    child.stdout.read.side_effect = read
    with (
        patch("workbench.models.execution_monitor.subprocess.Popen", return_value=child) as start,
        patch("workbench.models.execution_monitor.os.set_blocking"),
        patch("workbench.models.execution_monitor.monotonic", side_effect=lambda: clock),
        patch("workbench.models.execution_monitor.sleep"),
        patch("workbench.models.execution_monitor.log_event", wraps=log_event) as log,
        request_context("mock-execution"),
    ):
        run_execution(
            ["mock"],
            prompt=b"private",
            cwd=Path.cwd(),
            env={},
            events=CodexEvents(_ROLE),
            warning_seconds=300,
        )
        start.assert_called_once()
        child.kill.assert_not_called()
        child.wait.assert_not_called()
        child.stdin.close.assert_called_once()
        return log


def test_active_execution_has_no_total_deadline() -> None:
    active = b'{"type":"item.updated","item":{"type":"reasoning","text":"private"}}\n'
    log = _simulate_stream(
        [(seconds, active) for seconds in range(0, 7201, 240)]
        + [(7300, b'{"type":"turn.completed"}\n'), (7301, b"")]
    )
    log.assert_not_called()


def test_silence_warns_once_until_valid_activity_resumes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    log = _simulate_stream(
        [
            (0, None),
            (299, None),
            (300, None),
            (1800, b"private-bad-json\n"),
            (3600, None),
            (3700, b'{"type":"turn.st'),
            (3800, b'arted"}\n'),
            (4099, None),
            (4100, None),
            (9000, None),
            (9300, b'{"type":"turn.completed"}\n'),
            (9301, b""),
        ]
    )
    assert log.call_count == 2
    for call in log.call_args_list:
        assert call.args[0] == "execution.silent"
        assert call.kwargs == {"level": logging.WARNING, "role": _ROLE, "elapsed_ms": 300_000}
    output = capsys.readouterr().err
    assert output.count("WARNING | mock-execution | 执行暂无新事件，继续观察") == 2
    assert "private" not in str(log.call_args_list) + output


def _run_script(script: str, prompt: bytes = b"private") -> CodexEvents:
    events = CodexEvents(_ROLE)
    run_execution(
        [sys.executable, "-c", script],
        prompt=prompt,
        cwd=Path.cwd(),
        env=os.environ.copy(),
        events=events,
        warning_seconds=60,
    )
    return events


def test_recovers_after_bad_line_error_and_failed_tool(capsys: pytest.CaptureFixture[str]) -> None:
    script = (
        "import sys, os, time\n"
        "assert len(sys.stdin.buffer.read()) == 200000\n"
        "print('private-invalid')\n"
        'print(\'{"type":"error","message":"private"}\')\n'
        'print(\'{"type":"item.completed","item":{"type":"command_execution",'
        '"exit_code":1,"command":"private"}}\')\n'
        "print('{\"type\":\"turn.completed\"}', end='', flush=True)\n"
        "os.close(1)\n"
        "time.sleep(1.2)\n"
    )
    with request_context("monitor-test"):
        events = _run_script(script, b"x" * 200_000)
    assert events.has_completed and not events.has_failed and events.event_count == 3
    logs = capsys.readouterr().err
    assert "monitor-test" in logs and "private" not in logs


@pytest.mark.parametrize(
    ("action", "error"),
    [
        (
            'print(\'{"type":"turn.failed","error":{"message":"private"}}\', flush=True)',
            RuntimeError,
        ),
        ("os.close(1)", OSError),
    ],
)
def test_stops_and_reaps_failed_process_even_with_blocked_input(
    action: str, error: type[Exception], capsys: pytest.CaptureFixture[str]
) -> None:
    # 故意不读 stdin，防止同步写入大请求时错过已经到达的失败信号。
    script = f"import os,time\n{action}\ntime.sleep(10)"
    start = subprocess.Popen
    children: list[subprocess.Popen[bytes]] = []

    def record_child(command: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        child: subprocess.Popen[bytes] = start(command, **kwargs)
        children.append(child)
        return child

    before = monotonic()
    with (
        patch("workbench.models.execution_monitor.subprocess.Popen", side_effect=record_child),
        pytest.raises(error),
    ):
        _run_script(script, b"x" * 200_000)
    assert monotonic() - before < 5
    (child,) = children
    assert child.returncode is not None and child.returncode != 0
    assert child.stdin and child.stdin.closed and child.stdout and child.stdout.closed
    assert "private" not in capsys.readouterr().err


def test_exit_without_waiting_for_a_terminal_event_and_nonzero_exit() -> None:
    read = "import sys;sys.stdin.buffer.read();"
    assert not _run_script(read + "sys.exit(0)").has_failed
    with pytest.raises(subprocess.CalledProcessError) as caught:
        _run_script(read + "sys.exit(7)")
    assert caught.value.returncode == 7


def test_read_failure_is_fatal_and_does_not_log_original_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    child = MagicMock()
    child.__enter__.return_value = child
    child.poll.return_value = None
    child.stdout.read.side_effect = OSError("private-error")
    with (
        patch("workbench.models.execution_monitor.subprocess.Popen", return_value=child) as start,
        patch("workbench.models.execution_monitor.os.set_blocking"),
        request_context("mock-failure"),
        pytest.raises(OSError),
    ):
        _run_script("private-command")
    start.assert_called_once()
    child.kill.assert_called_once()
    child.__exit__.assert_called_once()
    output = capsys.readouterr().err
    assert "ERROR | mock-failure | 执行通道中断" in output and "private" not in output


def test_failed_turn_survives_partial_final_line_and_zero_exit() -> None:
    with pytest.raises(RuntimeError, match="本轮失败"):
        _run_script("import sys;sys.stdin.buffer.read();print('{\"type\":\"turn.failed\"}',end='')")
