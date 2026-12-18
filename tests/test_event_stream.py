"""用本地 Python 子进程验证实时事件通道，不依赖 Codex 或模型账号。"""

import os
import subprocess
import sys
from threading import Event

import pytest

from workbench.logger import get_request_id, request_context
from workbench.models.event_stream import _MAX_EVENT_BYTES, read_event_stream


def test_stream_delivers_before_child_exit_and_keeps_request_id() -> None:
    received = Event()
    events: list[tuple[str, bytes]] = []

    def handle_line(line: bytes) -> None:
        events.append((get_request_id(), line))
        received.set()

    script = "print('first', flush=True)\nvalue = input()\nprint(value, end='')"
    with request_context("stream-test"), read_event_stream(handle_line) as writer:
        with subprocess.Popen(
            [sys.executable, "-c", script], stdin=subprocess.PIPE, stdout=writer
        ) as child:
            try:
                assert received.wait(5) and child.poll() is None
            finally:
                child.communicate(b"last\n", timeout=5)
    assert writer.closed and child.returncode == 0
    assert events == [("stream-test", b"first"), ("stream-test", b"last")]


def test_invalid_events_are_drained_without_disclosing_content(
    capsys: pytest.CaptureFixture[str],
) -> None:
    events: list[bytes] = []

    def handle_line(line: bytes) -> None:
        if line.startswith(b"private"):
            raise ValueError("private-exception")
        events.append(line)

    script = (
        "import sys\n"
        "sys.stdout.buffer.write(b'private-input\\n' * 10000)\n"
        f"sys.stdout.buffer.write(b'x' * {_MAX_EVENT_BYTES * 2} + b'tail\\n\\nend\\r\\n')"
    )
    with read_event_stream(handle_line) as writer:
        subprocess.run([sys.executable, "-c", script], stdout=writer, check=True, timeout=10)
    assert events == [b"end"]
    output = capsys.readouterr().err
    assert output.count("WARNING") == 2
    assert "private" not in output


def test_stream_preserves_subprocess_timeout() -> None:
    with pytest.raises(subprocess.TimeoutExpired), read_event_stream(lambda _: None) as writer:
        subprocess.run(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            stdout=writer,
            timeout=0.1,
            check=True,
        )
    assert writer.closed


def test_inherited_writer_does_not_block_shutdown() -> None:
    events: list[bytes] = []
    with read_event_stream(events.append) as writer:
        inherited = os.dup(writer.fileno())
        writer.write(b"complete\npartial")
    try:
        assert events == [b"complete", b"partial"]
    finally:
        os.close(inherited)
