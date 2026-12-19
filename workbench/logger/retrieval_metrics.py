"""普通工作台和 SWE 独立计量代码辅助。模型正文不进入日志。"""

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from enum import StrEnum
from time import perf_counter
from typing import Literal, LiteralString

from .llm_log import get_request_id, is_current_request, log_event

_request: ContextVar[str | None] = ContextVar("retrieval_metrics", default=None)
type Stage = Literal["keywords", "locate", "filter"]
type SkipReason = Literal[
    "file_unavailable",
    "file_exact",
    "file_route",
    "file_few",
    "file_reuse",
    "file_changed",
    "file_limit",
    "index_scope",
    "index_unavailable",
    "index_reuse",
    "index_changed",
    "index_limit",
    "index_exact",
    "index_route",
    "index_few",
    "index_ambiguous",
    "index_static",
    "search_role",
    "search_limit",
    "search_mode",
    "search_failed",
    "search_gap",
    "search_format",
    "search_short",
    "search_files",
    "search_scope",
    "search_all",
    "search_private",
    "search_batch",
    "search_empty",
]
SKIP_MESSAGES: dict[SkipReason, LiteralString] = {
    "file_unavailable": "跳过 Gemma · 点名文件 · 快照或候选不可用",
    "file_exact": "跳过 Gemma · 点名文件 · 精确符号",
    "file_route": "跳过 Gemma · 点名文件 · 指定路由",
    "file_few": "跳过 Gemma · 点名文件 · 候选不足",
    "file_reuse": "跳过 Gemma · 点名文件 · 已判断或复用",
    "file_changed": "跳过 Gemma · 点名文件 · 快照变化",
    "file_limit": "跳过 Gemma · 点名文件 · 已用定位额度",
    "index_scope": "跳过 Gemma · 预检索 · 范围受限",
    "index_unavailable": "跳过 Gemma · 预检索 · 快照或索引不可用",
    "index_reuse": "跳过 Gemma · 预检索 · 复用快照",
    "index_changed": "跳过 Gemma · 预检索 · 快照变化",
    "index_limit": "跳过 Gemma · 预检索 · 已用定位额度",
    "index_exact": "跳过 Gemma · 预检索 · 精确符号",
    "index_route": "跳过 Gemma · 预检索 · 指定路由",
    "index_few": "跳过 Gemma · 预检索 · 候选不足",
    "index_ambiguous": "跳过 Gemma · 预检索 · 候选有歧义",
    "index_static": "跳过 Gemma · 预检索 · 保留静态结果",
    "search_role": "跳过 Gemma · 搜索 · 角色不参与",
    "search_limit": "跳过 Gemma · 搜索 · 已用筛选额度",
    "search_mode": "跳过 Gemma · 搜索 · 符号、配对或自动展开",
    "search_failed": "跳过 Gemma · 搜索 · 工具未成功",
    "search_gap": "跳过 Gemma · 搜索 · 截断、缺口或待补读",
    "search_format": "跳过 Gemma · 搜索 · 格式或内容不合规",
    "search_short": "跳过 Gemma · 搜索 · 搜索段不足 2400 字符",
    "search_files": "跳过 Gemma · 搜索 · 文件数不在 2–8 个范围",
    "search_scope": "跳过 Gemma · 搜索 · 范围或清单受限",
    "search_all": "跳过 Gemma · 搜索 · 要求列全",
    "search_private": "跳过 Gemma · 搜索 · 含脱敏内容",
    "search_batch": "跳过 Gemma · 搜索 · 同批前序已中止",
    "search_empty": "跳过 Gemma · 搜索 · 空结果",
}
SKIP_EVENTS = {"retrieval.skip_" + reason: reason for reason in SKIP_MESSAGES}
type Decision = tuple[str, Stage | SkipReason]
_trial: ContextVar[list[Decision] | None] = ContextVar("trial_attempts", default=None)
_trial_skips = ContextVar("trial_skips", default=False)


def record_skip(reason: SkipReason, role: StrEnum | None = None) -> None:
    """只计已启用请求内的实际判断。事件名及文案来自固定白名单。"""
    trial = _trial.get()
    request = get_request_id()
    if trial is not None:
        if not _trial_skips.get() or not is_current_request(request):
            return
        trial.append((request, reason))
    elif not is_current_request(_request.get()):
        return
    log_event("retrieval.skip_" + reason, SKIP_MESSAGES[reason], role=role)


@contextmanager
def measure_trial_attempts(*, runtime: bool = False) -> Iterator[list[Decision]]:
    """仅对本次 SWE 工作台作答记录调用，不发普通调度的启用事件。"""
    attempts: list[Decision] = []
    policy = _trial_skips.set(runtime)
    token = _trial.set(attempts)
    try:
        yield attempts
    finally:
        _trial.reset(token)
        _trial_skips.reset(policy)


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
