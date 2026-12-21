"""在空临时目录用已登录的 Codex CLI 只读评阅文本，不走开发角色分派。"""

import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir

from langchain_core.prompt_values import PromptValue

from backend.config import DevelopmentSettings
from workbench.logger.codex_events import CodexEvents

from .codex_workspace import CHILD_MARKER, build_child_environment, resolve_codex_cli
from .event_stream import read_event_stream
from .swe_driver import CODEX_EFFORT_OPTION

_DISABLED_FEATURES = (
    "shell_tool",
    "view_image",
    "apps",
    "plugins",
    "multi_agent",
    "hooks",
    "memories",
    "image_generation",
    "computer_use",
    "browser_use",
    "browser_use_external",
)


def request_judgment(
    prompt: PromptValue, *, settings: DevelopmentSettings, model: str, schema: str
) -> str:
    """仅由宿主指定模型、输出契约和权限。标准输入与原始 CLI 输出不进入日志。"""
    if not settings.enabled or CHILD_MARKER in os.environ:
        raise RuntimeError("未启用 Codex 或调用来源不允许再次调用")
    executable = resolve_codex_cli(settings)
    base = Path(gettempdir()) / "JobPilot"
    base.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=base, prefix="judge-") as directory:
        output = Path(directory, "reply.json")
        contract = Path(directory, "schema.json")
        contract.write_text(schema, encoding="utf-8")
        command = [
            executable,
            "exec",
            "--ephemeral",
            "--ignore-user-config",
            "--skip-git-repo-check",
            "--cd",
            directory,
            "--model",
            model,
            "--json",
            "--color",
            "never",
            "--sandbox",
            "read-only",
            "-c",
            'default_permissions=":read-only"',
            "-c",
            'approval_policy="never"',
            "-c",
            'web_search="disabled"',
            "-c",
            "mcp_servers={}",
            "-c",
            "project_doc_max_bytes=0",
            "-c",
            CODEX_EFFORT_OPTION,
            *(arg for feature in _DISABLED_FEATURES for arg in ("--disable", feature)),
            "--output-schema",
            str(contract),
            "--output-last-message",
            str(output),
            "-",
        ]
        events = CodexEvents(None)

        def check_event(line: bytes) -> None:
            # 评阅不需要工具。即使 CLI 正常退出也拒绝工具、失败或不完整回执。
            try:
                event = json.loads(line)
                if (
                    not isinstance(event, dict)
                    or not isinstance(event.get("type"), str)
                    or event["type"] == "error"
                ):
                    raise ValueError
                if event["type"].startswith("item."):
                    item = event.get("item")
                    if not isinstance(item, dict) or item.get("type") not in (
                        "agent_message",
                        "reasoning",
                    ):
                        raise ValueError
                events.handle_line(line)
            except (ValueError, RecursionError):
                events.has_failed = True

        try:
            with read_event_stream(check_event) as stream:
                subprocess.run(
                    command,
                    input=prompt.to_string().encode(),
                    cwd=directory,
                    env=build_child_environment(),
                    stdout=stream,
                    stderr=subprocess.DEVNULL,
                    timeout=settings.timeout_seconds,
                    check=True,
                    shell=False,
                )
        except (OSError, subprocess.SubprocessError):
            raise RuntimeError("Codex 评审调用未完成，未自动重试") from None
        if events.has_failed or not events.has_completed or not output.is_file():
            raise RuntimeError("Codex 评审状态无法确认")
        if output.stat().st_size > 128 * 1024:
            raise ValueError("评审回执超出限制")
        return output.read_text(encoding="utf-8")
