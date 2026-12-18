"""按文件身份和已读位置增量读取日志，多个浏览器共享同一份有界窗口。"""

import os
import re
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from threading import Lock
from typing import Literal

from pydantic import ValidationError

from workbench.logger.llm_log import LLM_LOG_FILE

from .monitor_events import EventBatch, MonitorEvent

_ARCHIVE = re.compile(re.escape(LLM_LOG_FILE) + r"\.(\d{4}-\d{2}-\d{2})")
_MAX_ROWS = 4000
_MAX_BYTES = 8 * 1024 * 1024
_MAX_LINE = 64 * 1024
_GUARD_BYTES = 128
type Update = tuple[int, Literal["snapshot", "append"], EventBatch]


@dataclass(frozen=True, slots=True)
class _LogFile:
    path: Path
    identity: tuple[int, int]
    size: int
    modified: int

    def read_from(self, offset: int) -> bytes:
        # 不跨轮询持有文件句柄，避免阻塞 Windows 下的午夜轮转。
        with self.path.open("rb") as file:
            opened = os.fstat(file.fileno())
            if (opened.st_dev, opened.st_ino) != self.identity or opened.st_nlink != 1:
                raise OSError("文件身份已改变")
            file.seek(offset)
            data = file.read(self.size - offset)
            if len(data) != self.size - offset:
                raise OSError("读取期间文件已截断")
            return data


def _list_files(directory: Path) -> tuple[_LogFile, ...]:
    if directory.resolve() != directory:
        raise OSError("日志目录不能经链接重定向")
    try:
        paths = list(directory.iterdir())
    except FileNotFoundError:
        return ()
    files: list[_LogFile] = []
    for path in paths:
        if path.name != LLM_LOG_FILE:
            match = _ARCHIVE.fullmatch(path.name)
            if not match:
                continue
            try:
                date.fromisoformat(match[1])
            except ValueError:
                continue
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or path.resolve() != path:
            raise OSError("日志必须是普通文件")
        files.append(_LogFile(path, (info.st_dev, info.st_ino), info.st_size, info.st_mtime_ns))
    return tuple(
        sorted(files, key=lambda f: (f.path.name == LLM_LOG_FILE, f.path.name), reverse=True)
    )


def _parse_line(line: bytes) -> MonitorEvent | None:
    if len(line) <= _MAX_LINE:
        try:
            return MonitorEvent.model_validate_json(line)
        except ValidationError:
            pass
    return None


def iter_history(directory: Path) -> Iterator[MonitorEvent | None]:
    """评测按时间顺序读完整归档。复用事件窗口的文件校验、单行上限和字段白名单。"""
    for source in reversed(_list_files(directory.absolute())):
        with source.path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            if (info.st_dev, info.st_ino) != source.identity or info.st_nlink != 1:
                raise OSError("日志轮转，请重新读取")
            remaining = source.size
            while remaining:
                line = stream.readline(min(remaining, _MAX_LINE + 2))
                if not line:
                    raise OSError("日志已截断")
                remaining -= len(line)
                oversized = len(line.rstrip(b"\r\n")) > _MAX_LINE
                while not line.endswith(b"\n") and remaining:
                    line = stream.readline(min(remaining, _MAX_LINE + 2))
                    if not line:
                        raise OSError("日志已截断")
                    remaining -= len(line)
                    oversized = True
                if line.endswith(b"\n"):
                    yield None if oversized else _parse_line(line.rstrip(b"\r\n"))
                elif source.path.name != LLM_LOG_FILE:
                    yield None


class EventFeed:
    """仅保留最近的窗口和上次增量。客户端漏过多个版本时重新发送完整快照。"""

    def __init__(self, directory: Path) -> None:
        self._directory = directory.absolute()
        self._lock = Lock()
        self._files: tuple[_LogFile, ...] | None = None
        self._offset = 0
        self._guard = b""
        self._rows: list[MonitorEvent | None] = []
        self._revision = 0
        self._snapshot = EventBatch()
        self._delta: EventBatch | None = None

    def read(self, since: int | None = None) -> Update | None:
        with self._lock:
            try:
                files = _list_files(self._directory)
                if files != self._files:
                    self._refresh(files)
                    self._files = files
            except (OSError, RuntimeError):
                if self._snapshot.source != "unavailable":
                    self._snapshot = EventBatch(source="unavailable")
                    self._revision += 1
                self._delta = self._files = None
                self._rows.clear()
            if since == self._revision:
                return None
            if since == self._revision - 1 and self._delta is not None:
                return self._revision, "append", self._delta
            return self._revision, "snapshot", self._snapshot

    def _read_append(self, files: tuple[_LogFile, ...]) -> bytes | None:
        previous = self._files
        if not previous or not files or files[1:] != previous[1:]:
            return None
        new, old = files[0], previous[0]
        if (
            new.path.name != LLM_LOG_FILE
            or new.path != old.path
            or new.identity != old.identity
            or new.size <= old.size
            or new.size - self._offset > _MAX_BYTES
        ):
            return None
        # 同一文件可能在两次轮询间被清空再写入。校验上次末尾，避免拼接旧内容。
        guard_length = len(self._guard)
        data = new.read_from(self._offset - guard_length)
        if not data.startswith(self._guard):
            return None
        return self._complete_lines(new, data)[guard_length:]

    def _complete_lines(self, file: _LogFile, data: bytes) -> bytes:
        end = data.rfind(b"\n") + 1
        self._offset = file.size - len(data) + end
        self._guard = data[max(0, end - _GUARD_BYTES) : end]
        return data[:end]

    def _read_history(self, files: tuple[_LogFile, ...]) -> tuple[list[bytes], bool]:
        remaining = _MAX_BYTES
        chunks: list[list[bytes]] = []
        count = 0
        truncated = False
        for file in files:
            if not remaining or count >= _MAX_ROWS:
                truncated = True
                break
            start = max(0, file.size - remaining)
            data = file.read_from(start)
            remaining -= len(data)
            if file.path.name == LLM_LOG_FILE:
                data = self._complete_lines(file, data)
            if start:
                truncated = True
                data = data.partition(b"\n")[2]
            lines = data.rsplit(b"\n", _MAX_ROWS - count + 1)[:-1]
            if len(lines) > _MAX_ROWS - count:
                truncated = True
                lines = lines[1:]
            chunks.append(lines)
            count += len(lines)
        return [line for chunk in reversed(chunks) for line in chunk], truncated

    def _refresh(self, files: tuple[_LogFile, ...]) -> None:
        data = self._read_append(files)
        if data is None:
            lines, truncated = self._read_history(files)
            self._rows = [_parse_line(line) for line in lines]
            self._delta = None
        else:
            if not data:
                return
            lines = data.rsplit(b"\n", _MAX_ROWS + 1)[:-1]
            new = [_parse_line(line) for line in lines[-_MAX_ROWS:]]
            has_overflow = len(lines) + len(self._rows) > _MAX_ROWS
            truncated = self._snapshot.truncated or has_overflow
            # 有坏行时，前端无法按有效事件数推算被移出窗口的行，需重置快照。
            should_reset = len(lines) > _MAX_ROWS or (
                has_overflow and (self._snapshot.skipped > 0 or None in new)
            )
            self._rows = (self._rows + new)[-_MAX_ROWS:]

        events = tuple(row for row in self._rows if row is not None)
        self._snapshot = EventBatch(
            events=events,
            skipped=len(self._rows) - len(events),
            truncated=truncated,
            source="ready" if events else "empty",
        )
        if data is not None:
            self._delta = (
                None
                if should_reset
                else EventBatch(
                    events=tuple(item for item in new if item is not None),
                    skipped=new.count(None),
                    truncated=truncated,
                    source=self._snapshot.source,
                )
            )
        self._revision += 1
