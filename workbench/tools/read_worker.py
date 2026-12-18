"""在一次工具调度内复用相同权限的只读沙箱。验证仍独立启动。"""

import os
import secrets
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from threading import Lock
from time import monotonic, sleep

_TIMEOUT_SECONDS = 30
_REQUEST_LIMIT = 1024 * 1024
_RESPONSE_LIMIT = 2 * _REQUEST_LIMIT
_BOOTSTRAP = (
    "import sys;sys.path.insert(0," + repr(str(Path(__file__).resolve().parents[2])) + ");"
    "from workbench.tools.agent_tools import run_worker;run_worker()"
)


def sandbox_command(executable: str, root: Path, verify: bool) -> list[str]:
    """固定沙箱参数。只有会话内、核验后的只读命令能切换到流模式。"""
    return [
        executable,
        "sandbox",
        "-C",
        str(root),
        "-P",
        ":workspace" if verify else ":read-only",
        "-c",
        "sandbox_workspace_write.network_access=false",
        "--",
        sys.executable,
        "-IB",
        "-X",
        "utf8",
        "-c",
        _BOOTSTRAP,
        str(root),
        "verify" if verify else "read",
    ]


def _exchange(child: subprocess.Popen[bytes], payload: bytes, deadline: float) -> bytes:
    source, target = child.stdout, child.stdin
    if source is None or target is None or child.poll() is not None:
        raise OSError("只读沙箱通道已关闭")
    if source.read(1) is not None:
        raise OSError("只读沙箱通道异常")
    # 随机标识将应答绑定到本批。保留原始 JSON 字节，交由 parse_replies 检查重复键。
    prefix = b'["' + secrets.token_hex(16).encode() + b'",'
    remaining = memoryview(prefix + payload + b"]\n")
    reply = bytearray()
    while monotonic() < deadline:
        if child.poll() is not None:
            raise OSError("只读沙箱提前退出")
        if remaining:
            written = target.write(remaining)
            if written:
                remaining = remaining[written:]
                continue
        chunk = source.read(64 * 1024)
        if chunk is None:
            sleep(0.005)
            continue
        if not chunk:
            raise OSError("只读沙箱应答中断")
        reply.extend(chunk)
        if remaining or len(reply) > _RESPONSE_LIMIT + len(prefix) + 2 or b"\r" in chunk:
            raise ValueError("只读沙箱应答异常")
        if b"\n" in chunk:
            if (
                not reply.startswith(prefix + b"[")
                or not reply.endswith(b"]]\n")
                or reply.count(b"\n") != 1
                or source.read(1) is not None
            ):
                raise ValueError("只读沙箱应答不匹配")
            return bytes(reply[len(prefix) : -2])
    raise subprocess.TimeoutExpired("codex sandbox", _TIMEOUT_SECONDS)


class _Session:
    def __init__(self) -> None:
        self.lock = Lock()
        self._child: subprocess.Popen[bytes] | None = None
        self._identity: tuple[list[str], dict[str, str]] | None = None
        self._closed = False

    def exchange(
        self, command: list[str], root: Path, env: dict[str, str], payload: bytes
    ) -> bytes:
        if self._closed:
            raise OSError("只读沙箱会话已关闭")
        command, env = command.copy(), env.copy()
        if (
            not command
            or not command[0]
            or not root.is_absolute()
            or command != sandbox_command(command[0], root, False)
            or not payload.startswith(b"[")
            or not payload.endswith(b"]")
            or len(payload) > _REQUEST_LIMIT
            or b"\n" in payload
            or b"\r" in payload
        ):
            raise ValueError("只读沙箱参数异常")
        deadline = monotonic() + _TIMEOUT_SECONDS
        if self._child is None:
            self._identity = command, env
            self._child = subprocess.Popen(
                [*command[:-1], "read-stream"],
                cwd=root,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
            for pipe in (self._child.stdin, self._child.stdout):
                if pipe is None:
                    raise OSError("缺少只读沙箱管道")
                os.set_blocking(pipe.fileno(), False)
        elif self._identity != (command, env):
            raise ValueError("只读沙箱参数已变化")
        return _exchange(self._child, payload, deadline)

    def close(self, *, failed: bool = False) -> None:
        self._closed = True
        self._identity = None
        child, self._child = self._child, None
        if child is None:
            return
        try:
            if child.stdin is not None:
                child.stdin.close()
            try:
                child.wait(timeout=0 if failed else 1)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=2)
        finally:
            if child.stdout is not None:
                child.stdout.close()


_current: ContextVar[_Session | None] = ContextVar("read_worker", default=None)


@contextmanager
def worker_session() -> Iterator[None]:
    """独立调度惰性启动自己的进程，退出后拒绝被复制的上下文继续调用。"""
    session = _Session()
    token = _current.set(session)
    try:
        yield
    finally:
        _current.reset(token)
        with session.lock:
            session.close()


def invalidate() -> None:
    """业务应答校验未通过时终止当前会话，禁止重发。"""
    session = _current.get()
    if session is not None:
        with session.lock:
            session.close(failed=True)


def exchange(command: list[str], root: Path, env: dict[str, str], payload: bytes) -> bytes | None:
    """仅在未启用会话时返回 None，允许调用方继续使用一次性沙箱。"""
    session = _current.get()
    if session is None:
        return None
    with session.lock:
        try:
            return session.exchange(command, root, env, payload)
        except BaseException:
            session.close(failed=True)
            raise
