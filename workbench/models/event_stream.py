"""两种 CLI 调用共用有界的 JSONL 分行和容错逻辑。"""

import logging
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import copy_context
from threading import Event, Thread
from typing import BinaryIO

from workbench.logger import log_event

_MAX_EVENT_BYTES = 1024 * 1024
READ_SIZE = 64 * 1024


class EventLines:
    """按块接收数据，保留跨块的半行，超长行一直丢弃到下一个换行。"""

    def __init__(self, on_line: Callable[[bytes], None]) -> None:
        self._on_line = on_line
        self._pending = bytearray()
        self._is_discarding = False
        self._has_oversized = False
        self._has_error = False

    @property
    def has_dropped_lines(self) -> bool:
        """需要完整双向协议的调用方可据此中止，普通日志流继续排空。"""
        return self._has_oversized or self._has_error

    def feed(self, chunk: bytes) -> None:
        parts = chunk.split(b"\n")
        for index, part in enumerate(parts):
            is_complete = index < len(parts) - 1
            if self._is_discarding or len(self._pending) + len(part) > _MAX_EVENT_BYTES:
                if not self._has_oversized:
                    log_event(
                        "stream.warning", "开发事件行超出长度限制，已跳过", level=logging.WARNING
                    )
                    self._has_oversized = True
                self._pending.clear()
                self._is_discarding = not is_complete
                continue
            self._pending.extend(part)
            if not is_complete:
                continue
            line = bytes(self._pending).rstrip(b"\r")
            self._pending.clear()
            if line:
                try:
                    self._on_line(line)
                except Exception:
                    # 单条解析失败仍需排空管道，避免阻塞 CLI。
                    if not self._has_error:
                        log_event(
                            "stream.warning", "开发事件处理失败，已跳过", level=logging.WARNING
                        )
                        self._has_error = True

    def finish(self) -> None:
        if self._pending:
            self.feed(b"\n")


def _drain_events(source: BinaryIO, finished: Event, on_line: Callable[[bytes], None]) -> None:
    lines = EventLines(on_line)
    while True:
        # 子进程退出后仍可能有后代持有管道写端。只排空现有数据，不依赖 EOF。
        is_finished = finished.is_set()
        try:
            chunk = source.read(READ_SIZE)
        except (OSError, ValueError):
            log_event("stream.warning", "开发事件流读取中断", level=logging.WARNING)
            return
        if chunk:
            lines.feed(chunk)
        elif is_finished:
            lines.finish()
            return
        else:
            finished.wait(0.02)


@contextmanager
def read_event_stream(on_line: Callable[[bytes], None]) -> Iterator[BinaryIO]:
    """返回可传给子进程 stdout 的二进制写端，事件回调沿用当前请求上下文。"""
    read_fd, write_fd = os.pipe()
    with (
        os.fdopen(read_fd, "rb", buffering=0) as source,
        os.fdopen(write_fd, "wb", buffering=0) as writer,
    ):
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
