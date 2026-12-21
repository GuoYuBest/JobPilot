"""在验证沙箱内运行固定的 Vite 内存构建，只接收有界的产物摘要。"""

import hashlib
import os
import re
import secrets
import subprocess
from contextlib import ExitStack
from pathlib import Path
from time import monotonic

from .tool_scope import ToolError

_WINDOWS = os.name == "nt"
_TIMEOUT_SECONDS = 45
# 与固定验证脚本同步复核。只统一 Git 工作副本的 CRLF，不能执行改写过的回执逻辑。
_SCRIPT_SHA256 = "f7d6b5e367a9901ee5ca0535a0c4798b370dcce92bd8e3966bb7c255e69f5ce8"
_REPORT = re.compile(
    rb"Vite OK: ([1-9][0-9]{0,8}) assets, ([1-9][0-9]{0,15}) bytes, sha256=[0-9a-f]{64}"
)


def _require_file(path: Path) -> None:
    if not path.is_absolute() or not path.is_file() or path.resolve() != path:
        raise ToolError("unavailable")


def _stop(child: subprocess.Popen[bytes]) -> None:
    if child.poll() is None:
        child.kill()


def _wait(child: subprocess.Popen[bytes], deadline: float, name: str) -> None:
    code = child.wait(timeout=max(0, deadline - monotonic()))
    if code:
        raise ToolError("check_failed", f"{name} 构建失败。", code)


def _build(frontend: Path, node: Path) -> bytes:
    script = frontend / "verify-build.ts"
    _require_file(script)
    with script.open("rb") as source:
        content = source.read(16384).replace(b"\r\n", b"\n")
    if hashlib.sha256(content).hexdigest() != _SCRIPT_SHA256:
        raise ToolError("unavailable")
    _require_file(node)
    if node.name.lower() != ("node.exe" if _WINDOWS else "node") or node.is_relative_to(frontend):
        raise ToolError("unavailable")
    # esbuild 对超过 1 MiB 的输入会尝试使用临时文件。目录不存在时原版自动走管道。
    temp = str(frontend / (".vite-" + secrets.token_hex(16)))
    if os.path.lexists(temp):
        raise ToolError("unavailable")
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() in {"SYSTEMROOT", "WINDIR", "LANG", "LC_ALL"}
    }
    env.update(TMP=temp, TEMP=temp, TMPDIR=temp)
    deadline = monotonic() + _TIMEOUT_SECONDS
    with ExitStack() as stack:
        service = None
        if _WINDOWS:
            binary = frontend / "node_modules/@esbuild/win32-x64/esbuild.exe"
            _require_file(binary)
            service = stack.enter_context(
                subprocess.Popen(
                    [binary, "--service=0.27.7", "--ping"],
                    cwd=frontend,
                    env=env,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
            )
            stack.callback(_stop, service)
        child = stack.enter_context(
            subprocess.Popen(
                [node, "--experimental-strip-types", script],
                cwd=frontend,
                env=env,
                stdin=service.stdout if service else subprocess.DEVNULL,
                stdout=service.stdin if service else subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
        )
        stack.callback(_stop, child)
        if service:
            # 必须立即释放父进程的管道引用，子进程才能在对端退出时收到 EOF。
            assert service.stdin is not None and service.stdout is not None
            service.stdin.close()
            service.stdout.close()
        _wait(child, deadline, "Vite")
        if service:
            _wait(service, deadline, "esbuild")
        assert child.stderr is not None
        os.set_blocking(child.stderr.fileno(), False)
        return child.stderr.read(256) or b""


def build_frontend(frontend: Path, node: Path) -> str:
    """调用方须先核实固定前端目录、无链接的依赖树和外部 Node 路径。"""
    try:
        report = _build(frontend, node)
    except subprocess.TimeoutExpired:
        raise ToolError("timeout") from None
    except OSError:
        raise ToolError("unavailable") from None
    match = _REPORT.fullmatch(report)
    if not match or not 2 <= int(match[1]) <= int(match[2]):
        raise ToolError("internal_error")
    return report.decode("ascii")
