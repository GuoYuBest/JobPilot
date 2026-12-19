"""普通工作台和 SWE 独立计量代码辅助。模型正文不进入日志。"""

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from time import perf_counter
from typing import Literal

from .llm_log import get_request_id, is_current_request, log_event

_request: ContextVar[str | None] = ContextVar("retrieval_metrics", default=None)
type Stage = Literal["keywords", "locate", "filter"]
_trial: ContextVar[list[tuple[str, Stage]] | None] = ContextVar("trial_attempts", default=None)


@contextmanager
def measure_trial_attempts() -> Iterator[list[tuple[str, Stage]]]:
    """仅对本次 SWE 工作台作答记录调用，不发普通调度的启用事件。"""
    attempts: list[tuple[str, Stage]] = []
    token = _trial.set(attempts)
    try:
        yield attempts
    finally:
        _trial.reset(token)


@contextmanager
def measure_retrieval() -> Iterator[None]:
    token = _request.set(get_request_id())
    try:
        log_event("retrieval.enabled", "本轮已开启 Gemma 代码检索")
        yield
    finally:
        _request.reset(token)


@contextmanager
def measure_attempt(
    stage: Stage | None, record_tokens: Callable[[int], None] | None
) -> Iterator[Callable[[int], None] | None]:
    """与离线用量回调共享模型上报值。缺少用量与明确的零分别记录。"""
    trial = _trial.get()
    request = get_request_id()
    if stage is None or not is_current_request(request if trial is not None else _request.get()):
        yield record_tokens
        return
    if trial is not None:
        trial.append((request, stage))
    total = None

    def record(count: int) -> None:
        nonlocal total
        total = count
        if record_tokens is not None:
            record_tokens(count)

    start = perf_counter()
    failed = True
    try:
        yield record
        failed = False
    finally:
        log_event(
            "retrieval.keywords"
            if stage == "keywords"
            else "retrieval.locate"
            if stage == "locate"
            else "retrieval.filter",
            "Gemma 代码辅助调用失败" if failed else "Gemma 代码辅助调用完成",
            level=logging.WARNING if failed else logging.INFO,
            status="failed" if failed else "completed",
            elapsed_ms=(perf_counter() - start) * 1000,
            gemma_tokens=total,
        )
