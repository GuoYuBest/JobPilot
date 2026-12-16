"""统一日志输出。只管理 jobpilot 命名空间，避免接管宿主以及第三方日志。"""

from __future__ import annotations

import logging
import re
import sys
import traceback
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from copy import copy
from datetime import date
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from threading import RLock
from time import perf_counter
from types import TracebackType
from typing import TYPE_CHECKING, TextIO, override
from uuid import uuid4

from langsmith.anonymizer import create_secret_anonymizer

if TYPE_CHECKING:
    from backend.config import LoggingSettings

_app = logging.getLogger("jobpilot")
_app.propagate = False
_lock = RLock()
_request_id = ContextVar("jobpilot_request_id", default="-")
_has_error_listener = ContextVar("jobpilot_error_listener", default=False)
_redact_secrets = create_secret_anonymizer()
# 先遮盖完整网址和敏感字段，避免通用规则只替换其中一段，留下查询参数或短凭据。
_PRIVATE_LOG_DATA = re.compile(
    r"""(?i)(?:authorization|cookie|api[_-]?key|token|password|secret|密码|密钥|验证码)"""
    r"""["']?\s*[:：=].*|\bbearer\s+\S+|https?://\S+|[\w.+-]+@[\w.-]+|(?<!\d)1[3-9]\d{9}(?!\d)"""
)


def get_logger(module: str) -> logging.Logger:
    """同一模块名始终取得同一日志器。"""
    return _app.getChild(module)


@contextmanager
def request_context(request_id: str | None = None) -> Iterator[str]:
    """给当前请求或任务绑定独立标识，退出时恢复外层标识。"""
    if request_id is None or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", request_id):
        request_id = uuid4().hex
    token = _request_id.set(request_id)
    try:
        yield request_id
    finally:
        _request_id.reset(token)


class _SafeFormatter(logging.Formatter):
    @override
    def format(self, record: logging.LogRecord) -> str:
        safe = copy(record)
        safe.name = record.name.removeprefix("jobpilot.")
        safe.__dict__["request_id"] = _request_id.get()
        safe.msg = record.getMessage().replace("\r", "\\r").replace("\n", "\\n")
        safe.args = ()
        safe.exc_text = None
        safe.stack_info = None
        line = _PRIVATE_LOG_DATA.sub("[已脱敏]", super().format(safe))
        return str(_redact_secrets(line))

    @override
    def formatException(
        self,
        ei: tuple[type[BaseException], BaseException, TracebackType | None]
        | tuple[None, None, None],
    ) -> str:
        # 逐帧保留文件名、函数和行号，避免输出原始错误、源码、绝对路径及局部变量。
        error = ei[1]
        seen: set[int] = set()
        lines = []
        while error is not None and id(error) not in seen:
            seen.add(id(error))
            lines.append(f"异常调用栈 {type(error).__name__}")
            for frame, number in traceback.walk_tb(error.__traceback__):
                code = frame.f_code
                lines.append(f"  {Path(code.co_filename).name}:{number}  {code.co_name}")
            error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
        return "\n".join(lines)


_formatter = _SafeFormatter(
    "%(asctime)s | %(levelname)s | %(name)s | request_id=%(request_id)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)


def _report_failure(message: str) -> None:
    # 默认 handleError 会向标准错误输出未脱敏的原始参数。
    with suppress(OSError, ValueError):
        if sys.stderr is not None:
            sys.stderr.write(f"WARNING | logger | {message}\n")


class _Console(logging.StreamHandler[TextIO]):
    @override
    def emit(self, record: logging.LogRecord) -> None:
        if sys.stderr is not None:
            self.stream = sys.stderr
            super().emit(record)

    @override
    def handleError(self, record: logging.LogRecord) -> None:
        _report_failure("控制台日志输出失败")


class _DailyLog(TimedRotatingFileHandler):
    """按自然日保留，停机或没有日志的日期也计入保留期。"""

    def __init__(self, directory: Path, days: int) -> None:
        self._days = days
        directory.mkdir(parents=True, exist_ok=True)
        super().__init__(directory / "jobpilot.log", when="midnight", encoding="utf-8")
        self._prune()

    def _prune(self) -> None:
        today = date.today()
        try:
            for path in Path(self.baseFilename).parent.glob("jobpilot.log.????-??-??"):
                try:
                    day = date.fromisoformat(path.suffix[1:])
                except ValueError:
                    continue
                if (today - day).days >= self._days and not path.is_symlink() and path.is_file():
                    path.unlink(missing_ok=True)
        except OSError:
            _report_failure("过期日志清理失败")

    @override
    def doRollover(self) -> None:
        super().doRollover()
        self._prune()

    @override
    def handleError(self, record: logging.LogRecord) -> None:
        _report_failure("日志文件写入失败，请检查权限和磁盘空间")


def _reset_console(level: str) -> None:
    for handler in list(_app.handlers):
        _app.removeHandler(handler)
        handler.close()
    console = _Console()
    console.setFormatter(_formatter)
    _app.addHandler(console)
    _app.setLevel(level)


def configure_logging(settings: LoggingSettings) -> None:
    """在后端启动时配置一次。重复调用会先释放旧文件，目录不可用时保留控制台。"""
    with _lock:
        _reset_console(settings.effective_level)
        directory = settings.directory or Path.home() / ".jobpilot" / "logs"
        try:
            handler = _DailyLog(directory, settings.retention_days)
        except OSError:
            get_logger("logger").warning("无法启用日志文件，暂时仅输出到控制台", exc_info=True)
            return
        handler.setFormatter(_formatter)
        _app.addHandler(handler)


def shutdown_logging() -> None:
    """释放文件句柄，保留启动前的安全控制台输出。"""
    with _lock:
        _reset_console("WARNING")


@contextmanager
def use_error_listener() -> Iterator[None]:
    """仅在绑定了 log_run 的调用内，交由外层监听器记录冒泡的异常。"""
    token = _has_error_listener.set(True)
    try:
        yield
    finally:
        _has_error_listener.reset(token)


@contextmanager
def log_operation(
    logger: logging.Logger,
    action: str,
    *,
    level: int = logging.INFO,
    expected: tuple[type[Exception], ...] = (),
    error_level: int = logging.ERROR,
) -> Iterator[dict[str, int | bool]]:
    """记录非 LangChain 操作的结果和耗时。异常按原类型、原调用栈抛出。"""
    started = perf_counter()
    stats: dict[str, int | bool] = {}
    try:
        yield stats
    except Exception as exc:
        if _has_error_listener.get():
            raise
        is_expected = isinstance(exc, expected)
        logger.log(
            logging.WARNING if is_expected else error_level,
            "%s失败 | %s | 耗时 %.2f ms",
            action,
            type(exc).__name__,
            (perf_counter() - started) * 1000,
            exc_info=not is_expected,
        )
        raise
    else:
        if logger.isEnabledFor(level):
            elapsed_ms = (perf_counter() - started) * 1000
            counts = "".join(
                f" | {key}={value}" for key, value in stats.items() if type(value) in (int, bool)
            )
            logger.log(level, "%s完成%s | 耗时 %.2f ms", action, counts, elapsed_ms)


# 配置文件读取失败时也要有安全的诊断信息。此时不打开文件。
if not _app.handlers:
    _reset_console("WARNING")
