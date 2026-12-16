"""在 subprocess.run 管理进程和超时的同时，逐行读取 Codex 事件。"""

import logging
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import copy_context
from threading import Event, Thread
from typing import BinaryIO

from core.logger import log_event

_MAX_EVENT_BYTES = 1024 * 1024


def _drain_events(source: BinaryIO, finished: Event, on_line: Callable[[bytes], None]) -> None:
    pending = bytearray()
    is_discarding = has_oversized = has_error = False
    while True:
        # 子进程退出后仍可能有后代持有管道写端。只排空现有数据，不依赖 EOF。
        is_finished = finished.is_set()
        try:
            chunk = source.readline(_MAX_EVENT_BYTES + 1)
        except (OSError, ValueError):
            log_event("stream.warning", "开发事件流读取中断", level=logging.WARNING)
            return
        if not chunk and not is_finished:
            finished.wait(0.02)
            continue
        if not chunk and not pending:
            return
        if is_discarding or len(pending) + len(chunk) > _MAX_EVENT_BYTES:
            if not has_oversized:
                log_event("stream.warning", "开发事件行超出长度限制，已跳过", level=logging.WARNING)
                has_oversized = True
            pending.clear()
            is_discarding = not chunk.endswith(b"\n")
            continue
        pending.extend(chunk)
        if chunk and not chunk.endswith(b"\n"):
            continue
        line = bytes(pending).rstrip(b"\r\n")
        pending.clear()
        if line:
            try:
                on_line(line)
            except Exception:
                # 日志解析失败也要继续排空，否则 CLI 可能阻塞在写入管道的操作上。
                if not has_error:
                    log_event("stream.warning", "开发事件处理失败，已跳过", level=logging.WARNING)
                    has_error = True


@contextmanager
def read_event_stream(on_line: Callable[[bytes], None]) -> Iterator[BinaryIO]:
    """返回可传给子进程 stdout 的二进制写端，事件回调沿用当前请求上下文。"""
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as source, os.fdopen(write_fd, "wb", buffering=0) as writer:
        os.set_blocking(read_fd, False)
        finished = Event()
        reader = Thread(
            target=copy_context().run,
            args=(_drain_events, source, finished, on_line),
            daemon=True,
        )
        reader.start()
        try:
            yield writer
        finally:
            finished.set()
            reader.join(timeout=2)
            if reader.is_alive():
                log_event(
                    "stream.warning", "开发事件流收尾超时，部分事件可能缺失", level=logging.WARNING
                )
