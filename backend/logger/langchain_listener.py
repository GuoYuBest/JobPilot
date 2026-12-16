"""供 LangChain Runnable.with_listeners 使用的本地日志回调。"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from .log_manager import get_logger

if TYPE_CHECKING:
    from langchain_core.tracers.schemas import Run

_logger = get_logger("langchain")
_ACTION_NAMES = {
    "retriever": "文档检索",
    "llm": "模型推理",
    "tool": "工具调用",
    "chain": "链执行",
}


def log_run(run: Run) -> None:
    """将 LangChain 提供的耗时从秒换算为毫秒，仅记录类别、状态和必要计数。"""
    action = _ACTION_NAMES.get(run.run_type, "LangChain 调用")
    elapsed_ms = (run.latency or 0.0) * 1000
    if run.error is not None:
        # run.error 是可能包含提示词、请求体和源码的字符串，不能直接写入日志。
        _logger.error("%s失败 | 耗时 %.2f ms", action, elapsed_ms, exc_info=sys.exception())
        return
    docs = (run.outputs or {}).get("documents") if run.run_type == "retriever" else None
    count_text = f" | 命中数={len(docs)}" if isinstance(docs, list) else ""
    _logger.info("%s完成%s | 耗时 %.2f ms", action, count_text, elapsed_ms)
