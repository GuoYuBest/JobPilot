"""使用 LangChain 已记录的运行树和时长，只提取开发阶段需要的指标。"""

from __future__ import annotations

import logging
from enum import StrEnum
from typing import TYPE_CHECKING

from .llm_log import log_event

if TYPE_CHECKING:
    from langchain_core.tracers.schemas import Run


def log_chain_start(run: Run, *, role: StrEnum | None = None) -> None:
    if role is None:
        log_event("intent.started", "开始识别意图")
    else:
        log_event("agent.started", "已调用 Agent，开始处理", role=role)


def log_chain_end(run: Run, *, role: StrEnum | None = None) -> None:
    """回调只绑定到最外层链。每次推理取模型子记录的 latency，避免将整条链当作模型耗时。"""
    stage = "intent" if role is None else "agent"
    pending = list(reversed(run.child_runs))
    while pending:
        child = pending.pop()
        pending.extend(reversed(child.child_runs))
        if child.run_type in ("llm", "chat_model"):
            has_error = child.error is not None
            log_event(
                "model.failed" if has_error else "model.completed",
                "模型调用失败" if has_error else "模型调用完成",
                level=logging.WARNING if has_error else logging.INFO,
                role=role,
                stage=stage,
                elapsed_ms=round(child.latency * 1000, 2) if child.latency is not None else None,
            )
    has_error = run.error is not None
    log_event(
        "chain.failed" if has_error else "chain.completed",
        "链执行失败" if has_error else "链执行完成",
        level=logging.ERROR if has_error else logging.INFO,
        exc_info=has_error,
        role=role,
        stage=stage,
        elapsed_ms=round(run.latency * 1000, 2) if run.latency is not None else None,
    )
