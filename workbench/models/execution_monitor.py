"""已授权执行的进程与事件监测。静默本身不构成失败。"""

import logging
import os
import subprocess
from pathlib import Path
from time import monotonic, sleep

from workbench.logger import log_event
from workbench.logger.codex_events import CodexEvents
from workbench.workflow.intent.task_state import MonitoringInterruptedError

from .event_stream import READ_SIZE, EventLines

_POLL_SECONDS = 0.05
_EXIT_GRACE_SECONDS = 1


def _observe_execution(
    child: subprocess.Popen[bytes], prompt: bytes, events: CodexEvents, warning_seconds: int
) -> None:
    source, target = child.stdout, child.stdin
    if source is None or target is None:
        raise OSError("缺少执行管道")
    # 两端均为无缓冲管道。即使子进程未读取完整输入，也能及时处理失败事件。
    os.set_blocking(source.fileno(), False)
    os.set_blocking(target.fileno(), False)
    remaining = memoryview(prompt)
    lines = EventLines(events.handle_line)
    last_activity = monotonic()
    has_warned = False
    has_eof = False
    while True:
        # 先核对进程再读，以免漏掉退出前刚写入的失败事件。
        exit_code = child.poll()
        count = events.event_count
        # 无缓冲非阻塞 read 返回 None 表示暂时无数据，只有 b"" 表示 EOF。
        chunk = None if has_eof else source.read(READ_SIZE)
        if chunk:
            lines.feed(chunk)
        elif chunk == b"" or exit_code is not None:
            has_eof = True
            lines.finish()
        if events.has_failed:
            raise RuntimeError("Codex 本轮失败")
        if exit_code is not None:
            if exit_code:
                raise subprocess.CalledProcessError(exit_code, child.args)
            if chunk:
                continue
            if remaining:
                raise OSError("执行输入未送达")
            return
        if has_eof and not events.has_completed:
            # 正常退出时管道可能先于进程关闭。仅在提前 EOF 后核实是否仍然存活。
            try:
                child.wait(timeout=_EXIT_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                if child.poll() is None:
                    raise OSError("执行事件通道提前关闭") from None
            continue

        if events.event_count != count:
            last_activity = monotonic()
            has_warned = False
        elif not has_warned and (silent_seconds := monotonic() - last_activity) >= warning_seconds:
            log_event(
                "execution.silent",
                "执行暂无新事件，继续观察",
                role=events.role,
                level=logging.WARNING,
                elapsed_ms=round(silent_seconds * 1000, 2),
            )
            has_warned = True
        if not target.closed:
            written = target.write(remaining)
            if written:
                remaining = remaining[written:]
            if not remaining:
                target.close()
            if written:
                continue
        if not chunk:
            sleep(_POLL_SECONDS)


def run_execution(
    command: list[str],
    *,
    prompt: bytes,
    cwd: Path,
    env: dict[str, str],
    events: CodexEvents,
    warning_seconds: int,
) -> None:
    """仅启动一次。观察失败或宿主中断时先结束仍存活的子进程，再由上下文回收。"""
    with subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
        shell=False,
    ) as child:
        try:
            _observe_execution(child, prompt, events, warning_seconds)
        except (OSError, ValueError) as error:
            log_event("stream.failed", "执行通道中断", role=events.role, level=logging.ERROR)
            raise MonitoringInterruptedError("执行通道中断") from error
        finally:
            if child.poll() is None:
                child.kill()
