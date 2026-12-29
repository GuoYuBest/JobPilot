"""Read supported reasoning effort from the installed Codex model catalog."""

import json
import os
import subprocess
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import TypeAdapter

from backend.config import get_development_settings
from backend.config.settings import CodexModel

from .codex_workspace import (
    project_codex_model,
    read_native_role_definition,
    resolve_codex_cli,
)

_SAFE_EFFORTS = ("low", "medium", "high")
_MAX_CATALOG_BYTES = 2 * 1024 * 1024


def _bundled_efforts(output: bytes, model: str) -> tuple[str, ...]:
    if len(output) > _MAX_CATALOG_BYTES:
        return ()
    document = json.loads(output)
    models = document.get("models") if isinstance(document, dict) else None
    if not isinstance(models, list):
        return ()
    matches = [entry for entry in models if isinstance(entry, dict) and entry.get("slug") == model]
    if len(matches) != 1:
        return ()
    efforts = matches[0].get("supported_reasoning_levels")
    if not isinstance(efforts, list):
        return ()
    return tuple(
        value
        for value in _SAFE_EFFORTS
        if any(isinstance(choice, dict) and choice.get("effort") == value for choice in efforts)
    )


@lru_cache(maxsize=8)
def _catalog_options(executable: str, model: str, executable_modified: int) -> tuple[str, ...]:
    # The installed CLI's bundled-only listing never starts a role or refreshes a remote catalog.
    with TemporaryDirectory(prefix="jobpilot-catalog-") as directory:
        keys = {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "TEMP", "TMP"}
        env = {key: value for key, value in os.environ.items() if key.upper() in keys}
        env["CODEX_HOME"] = directory
        completed = subprocess.run(
            [executable, "debug", "models", "--bundled"],
            cwd=directory,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=5,
        )
        return _bundled_efforts(completed.stdout, model)


def effective_agent_model(role: str) -> str:
    """Resolve the model selected by the role before applying a saved effort."""
    if role == "pilot":
        model, _ = get_development_settings().resolve_role()
        if model is not None:
            return model
    else:
        _, definition = read_native_role_definition(role)
        if "model" in definition:
            return TypeAdapter(CodexModel).validate_python(definition["model"], strict=True)
    return project_codex_model(resolve_codex_cli(get_development_settings()))


def agent_effort_options(role: str) -> tuple[str | None, tuple[str, ...]]:
    """Advertise only policy-compatible effort for the role's effective model."""
    try:
        model = effective_agent_model(role)
    except (OSError, RuntimeError, ValueError):
        return None, ()
    try:
        settings = get_development_settings()
        executable = resolve_codex_cli(settings)
        options = _catalog_options(executable, model, Path(executable).stat().st_mtime_ns)
        maximum = settings.reasoning.maximum
        allowed = (
            _SAFE_EFFORTS[: _SAFE_EFFORTS.index(maximum) + 1]
            if maximum in _SAFE_EFFORTS
            else _SAFE_EFFORTS
        )
        return model, tuple(option for option in options if option in allowed)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return model, ()


def require_agent_effort(role: str, model: str, effort: str) -> None:
    """Recheck a frozen effort against the live role model before launch."""
    active_model, available = agent_effort_options(role)
    if active_model != model:
        raise ValueError("角色当前模型与任务冻结的模型不匹配")
    if effort not in available:
        raise ValueError("无法确认任务冻结的推理档位受当前模型和策略支持")
