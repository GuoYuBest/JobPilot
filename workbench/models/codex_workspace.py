"""Codex 子进程环境、工作目录、评测副本与沙箱参数。"""

import json
import os
import shutil
import subprocess
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir
from threading import Event
from time import monotonic
from typing import IO, Any
from uuid import uuid4

from pydantic import TypeAdapter

from backend.config import DevelopmentSettings
from backend.config.settings import CodexModel
from workbench.tools.evidence_gate import check_workspace
from workbench.workflow.agent_settings import RoleEffort

from .event_stream import read_event_stream
from .swe_driver import (
    PILOT_PERMISSION_PROFILE,
    PILOT_SANDBOX_MODE,
    codex_effort_option,
    fork_enabled,
    planning_session,
)

CHILD_MARKER = "JOBPILOT_CODEX_CHILD"
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_TESTER_ROLE_FILE = _PROJECT_ROOT / "workbench" / "agents" / "pilot-tester.toml"
_REVIEWER_ROLE_FILE = _PROJECT_ROOT / "workbench" / "agents" / "pilot-reviewer.toml"


@dataclass(frozen=True)
class _Evaluation:
    root: Path
    model: str
    runtime_policy: bool

    @property
    def fixed(self) -> bool:
        return not self.runtime_policy


_EVALUATION: ContextVar[_Evaluation | None] = ContextVar("swe_workspace", default=None)


def current_evaluation() -> _Evaluation | None:
    return _EVALUATION.get()


@contextmanager
def evaluation_workspace(model: str, *, runtime_policy: bool = False) -> Iterator[Path]:
    """仅供本机代码评测。宿主创建新目录，调用方不能指定已有项目路径。"""
    if CHILD_MARKER in os.environ or _EVALUATION.get() is not None:
        raise RuntimeError("禁止嵌套代码评测")
    if type(runtime_policy) is not bool or (runtime_policy and fork_enabled()):
        raise ValueError("实际调度策略仅限独立评测")
    # Windows 的 mkdtemp 会创建仅所有者可访问的目录，受限角色无法读取。
    # 使用系统临时区的继承权限，只创建和清理本次独立副本，不改已有目录 ACL。
    base = Path(gettempdir()).resolve()
    root = base / f"JobPilot-swe-{uuid4().hex}"
    root.mkdir(mode=0o777 if os.name == "nt" else 0o700)
    try:
        calibrated = TypeAdapter(CodexModel).validate_python(model, strict=True)
        token = _EVALUATION.set(_Evaluation(root, calibrated, runtime_policy))
        try:
            with planning_session():
                yield root
        finally:
            _EVALUATION.reset(token)
    finally:
        if root.resolve() != root or root.parent != base or root.is_symlink() or root.is_junction():
            raise OSError("代码评测目录被重定向")
        if os.name == "nt":
            for item in (root / ".git" / "objects").rglob("*"):
                if item.is_file() and item.resolve() == item and not item.is_symlink():
                    item.chmod(0o600)
        shutil.rmtree(root)


def in_evaluation() -> bool:
    return _EVALUATION.get() is not None


def evaluation_root() -> Path | None:
    current = _EVALUATION.get()
    return current.root if current else None


def codex_command(
    executable: str,
    can_write: bool,
    *,
    native_agents: bool = False,
    native_role: bool = False,
    pilot: bool = False,
    pilot_effort: RoleEffort | None = None,
) -> tuple[Path, list[str]]:
    """共用 CLI 沙箱和工具限制，单独配置 Pilot 的会话权限。"""
    evaluation = _EVALUATION.get()
    if native_role and evaluation:
        raise ValueError("日常角色推理档位不能用于独立评测")
    if pilot and (not native_role or can_write):
        raise ValueError("Pilot 仅支持无执行授权的日常角色会话")
    if pilot_effort is not None and not pilot:
        raise ValueError("推理档位覆盖仅供 Pilot 调用")
    root = evaluation.root if evaluation else _PROJECT_ROOT
    if pilot:
        sandbox, profile = PILOT_SANDBOX_MODE, PILOT_PERMISSION_PROFILE
    else:
        sandbox, profile = (
            ("workspace-write", ":workspace") if can_write else ("read-only", ":read-only")
        )
    command = [
        executable,
        "exec",
        "--ephemeral",
        "--json",
        "--color",
        "never",
        "--cd",
        str(root),
        "--sandbox",
        sandbox,
        "-c",
        f'default_permissions="{profile}"',
        "--disable",
        "apps",
        "-c",
        'approval_policy="never"',
        "-c",
        codex_effort_option(native_role, pilot_effort),
        "-c",
        'web_search="disabled"',
        "-c",
        f'shell_environment_policy.set.{CHILD_MARKER}="1"',
    ]
    if check_workspace(root) is not None:
        if not evaluation or evaluation.fixed or native_agents or fork_enabled():
            raise ValueError("独占定位仅限独立运行策略评测")
        command.extend(["--disable", "shell_tool", "--disable", "view_image"])
    if native_agents:
        if not evaluation or not evaluation.fixed or not can_write or fork_enabled():
            raise ValueError("原生多 Agent 仅限固定模型的独立直连副本")
        command.extend(
            [
                "-c",
                "features.multi_agent=true",
                "-c",
                "features.multi_agent_v2=true",
                "-c",
                "agents.max_threads=3",
                "-c",
                "agents.max_depth=1",
                "-c",
                f'model="{evaluation.model}"',
            ]
        )
    else:
        command.extend(["--disable", "multi_agent"])
    if evaluation:
        if evaluation.fixed:
            command.extend(["--model", evaluation.model])
        command.extend(
            [
                "-c",
                "mcp_servers={}",
                "--disable",
                "plugins",
                "--disable",
                "memories",
                "--disable",
                "hooks",
                "--disable",
                "browser_use",
                "--disable",
                "computer_use",
                "--disable",
                "image_generation",
                "-c",
                "sandbox_workspace_write.network_access=false",
            ]
        )
    return root, command


def configured_codex_model() -> str:
    """按本机 CLI 配置解析选中配置组的模型，供需要固定模型名的调用复用。"""
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        with (home / "config.toml").open("rb") as source:
            config = tomllib.load(source)
        profile = config.get("profile")
        selected = config["profiles"][profile] if profile else {}
        return TypeAdapter(CodexModel).validate_python(
            selected.get("model", config.get("model")), strict=True
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise ValueError("无法核实 Codex 模型名") from None


def project_codex_model(executable: str) -> str:
    """Let Codex resolve inherited settings with the same project cwd as native launch."""
    initialized, resolved = Event(), Event()
    model: object = None

    def receive(line: bytes) -> None:
        nonlocal model
        message = json.loads(line)
        if not isinstance(message, dict) or "method" in message:
            return
        result = message.get("result") if "error" not in message else None
        if message.get("id") == 1 and isinstance(result, dict):
            initialized.set()
        elif message.get("id") == 2:
            config = result.get("config") if isinstance(result, dict) else None
            model = config.get("model") if isinstance(config, dict) else None
            resolved.set()

    def send(target: IO[bytes], **request: object) -> None:
        target.write(json.dumps(request).encode() + b"\n")
        target.flush()

    with (
        TemporaryDirectory(prefix="jobpilot-project-config-") as log_dir,
        read_event_stream(receive) as output,
    ):
        with subprocess.Popen(
            [
                executable,
                "-c",
                "analytics.enabled=false",
                "--disable",
                "plugins",
                "--disable",
                "memories",
                "--disable",
                "hooks",
                "app-server",
                "--listen",
                "stdio://",
                "--log-dir",
                log_dir,
            ],
            cwd=_PROJECT_ROOT,
            env=build_child_environment(),
            stdin=subprocess.PIPE,
            stdout=output,
            stderr=subprocess.DEVNULL,
        ) as child:
            try:
                if child.stdin is None:
                    raise ValueError("无法读取 Codex 项目配置")
                deadline = monotonic() + 5
                send(
                    child.stdin,
                    id=1,
                    method="initialize",
                    params={"clientInfo": {"name": "jobpilot", "version": "1"}},
                )
                if not initialized.wait(max(0, deadline - monotonic())):
                    raise ValueError("无法初始化 Codex 配置查询")
                send(child.stdin, method="initialized")
                send(
                    child.stdin,
                    id=2,
                    method="config/read",
                    params={"cwd": str(_PROJECT_ROOT), "includeLayers": False},
                )
                if not resolved.wait(max(0, deadline - monotonic())):
                    raise ValueError("无法读取 Codex 项目配置")
            finally:
                if child.poll() is None:
                    child.kill()
    return TypeAdapter(CodexModel).validate_python(model, strict=True)


def read_native_role_definition(role: str) -> tuple[Path, dict[str, Any]]:
    """Read the project registration or a template pinned by the launcher."""
    if role == "pilot_tester":
        source = _TESTER_ROLE_FILE
    elif role == "pilot_reviewer":
        source = _REVIEWER_ROLE_FILE
    elif role in ("pilot_manager", "pilot_developer"):
        root = _PROJECT_ROOT.resolve()
        registration = root / ".codex" / "config.toml"
        if not registration.resolve().is_relative_to(root):
            raise ValueError("原生角色注册超出项目范围")
        with registration.open("rb") as stream:
            project = tomllib.load(stream)
        try:
            config_file = project["agents"][role]["config_file"]
        except (KeyError, TypeError):
            raise ValueError("无法核实原生角色注册") from None
        if not isinstance(config_file, str) or not config_file.strip():
            raise ValueError("无法核实原生角色注册")
        source = (registration.parent / config_file).resolve()
        if not source.is_relative_to(root):
            raise ValueError("原生角色定义超出项目范围")
    else:
        raise ValueError("无法核实原生角色定义")
    with source.open("rb") as stream:
        return source, tomllib.load(stream)


def resolve_codex_cli(settings: DevelopmentSettings) -> str:
    executable = shutil.which(settings.codex_executable)
    if (
        not executable
        or not Path(executable).is_absolute()
        or (os.name == "nt" and Path(executable).suffix.lower() != ".exe")
    ):
        raise RuntimeError("未找到可用的 Codex CLI")
    return executable


def build_child_environment() -> dict[str, str]:
    """保留本机登录环境，不沿用 API 凭据或桌面父会话。"""
    env = os.environ.copy()
    for key in (
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "CODEX_API_KEY",
        "CODEX_THREAD_ID",
        "CODEX_SESSION_ID",
        "CODEX_TOOL_CALL_ID",
        "CODEX_APP_TOOLS_PIPE_PATH",
        "CODEX_PERMISSION_PROFILE",
    ):
        env.pop(key, None)
    env[CHILD_MARKER] = "1"
    return env
