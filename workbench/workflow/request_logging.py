"""工作台宿主的新请求事件和开发版本标识。"""

import hashlib
from functools import cache
from pathlib import Path
from typing import Literal

from workbench.logger import log_event
from workbench.logger.event_labels import summarize_request


@cache
def development_build_id() -> str | None:
    """只标识宿主开发代码和角色提示词，不读取凭据、项目资料或用户配置。"""
    root = Path(__file__).resolve().parents[1]
    digest = hashlib.sha256()
    try:
        for folder in (
            "capture",
            "workflow",
            "workflow/intent",
            "agents",
            "agents/prompts",
            "models",
            "tools",
            "context",
            "config",
            "retrieval",
            "logger",
        ):
            sources = sorted(
                p for p in (root / folder).iterdir() if p.suffix in {".py", ".ts", ".sql"}
            )
            if not sources:
                return None
            for path in sources:
                if path.is_symlink() or not path.resolve().is_relative_to(root):
                    return None
                digest.update(path.relative_to(root).as_posix().encode())
                digest.update(hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).digest())
    except OSError:
        return None
    return digest.hexdigest()[:16]


def log_request_start(
    text: str,
    *,
    execute: bool,
    entry: Literal["chat", "manual"],
    previous_request: str = "",
) -> None:
    """按新请求的统一契约写入版本和固定词表生成的摘要。"""
    log_event(
        "request.started",
        "开发请求开始",
        authorized=execute is True,
        entry=entry,
        build_id=development_build_id(),
        request_summary=summarize_request(text, previous_request=previous_request),
    )
