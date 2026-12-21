"""主 Codex 在首次改动前执行 start，独立验收后用 finish 补录实际材料。"""

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from uuid import UUID

from backend.config import get_assist_llm, get_development_settings
from backend.config.settings import CaptureSettings
from workbench.logger import configure_llm_logging, request_context, shutdown_llm_logging
from workbench.logger.llm_log import DESKTOP_FAILURES, log_desktop_failure
from workbench.models.codex_workspace import CHILD_MARKER, in_evaluation
from workbench.models.query_features import select_candidates
from workbench.monitor.backend.json_body import parse_unique_json
from workbench.retrieval.code_search import build_candidate_cards, rank_symbols
from workbench.retrieval.index import SourceIndex
from workbench.tools.tool_scope import list_sources, read_text, source_scope

from .candidate_sources import desktop_candidate
from .desktop_source import (
    _PENDING,
    Completion,
    DesktopSource,
    DesktopTask,
    ErrorReport,
    ReportSource,
    check_text,
    desktop_request,
)
from .sample_store import open_samples
from .session import _revision, desktop_capture

_ROOT = Path(__file__).resolve().parents[2]


def _context(*, report: bool = False) -> tuple[str, CaptureSettings]:
    if Path.cwd() != _ROOT or CHILD_MARKER in os.environ or in_evaluation():
        raise ValueError("非桌面开发入口")
    thread = UUID(os.environ["CODEX_THREAD_ID"]).hex
    config = get_development_settings()
    if not (
        config.enabled
        and config.agent_provider == "codex"
        and not config.auto_route
        and config.capture.enabled
        and any(config.capture.stages.model_dump().values())
        and (
            report
            or (
                config.capture.stages.b
                and config.project_retrieval == "gemma_code"
                and config.gemma_stages.b
            )
        )
    ):
        raise ValueError("未启用桌面定位采集")
    return thread, config.capture


def _freeze(task: DesktopTask, thread: str) -> tuple[DesktopSource, list[str]]:
    revision = _revision()
    if not revision:
        raise ValueError("无法确认起点版本")
    with source_scope(selected=frozenset(task.files)):
        if set(list_sources(_ROOT, tracked_only=True)) != set(task.files):
            raise ValueError("不在授权清单内")
        sources = {name: read_text(_ROOT, name) for name in task.files}
    index = SourceIndex(sources)
    if index.errors or index.duplicates:
        raise ValueError("无法确认唯一的源码定义")
    pool = rank_symbols(task.task, index.definitions, candidate_pool=True, limit=8)
    cards = [check_text(card) for card in build_candidate_cards(pool)]
    if not cards or _revision() != revision:
        raise ValueError("无定位候选或起点已变化")
    source = DesktopSource(
        **task.model_dump(),
        version=3,
        source="desktop",
        revision=revision,
        request_id=desktop_request(thread, revision, task.task),
        stages={"b": True},
        snapshots={k: hashlib.sha256(text.encode()).hexdigest() for k, text in sources.items()},
    )
    return source, cards


def _start(task: DesktopTask) -> dict[str, object]:
    thread, settings = _context()
    get_assist_llm("retrieval").require_gemma()
    source, cards = _freeze(task, thread)
    with (
        request_context(source.request_id),
        desktop_capture(settings, source.request_id, source.model_dump_json()) as scope,
    ):
        print("desktop.snapshot_ready", file=sys.stderr, flush=True)
        try:
            select_candidates(task.task, cards, for_definitions=True)
        except RuntimeError:
            # 错答也保留。下方通过真实调用和消息检查区分错答、无响应与预检失败。
            pass
        scope.outcome = _PENDING
    if scope.failed:
        raise RuntimeError("采集不完整")
    with open_samples() as store:
        snapshot = next(store.review_sources(settings.retention_days, scope.run))
        (batch,) = snapshot.runs
        desktop_candidate(batch)
    # 只返回静态卡号与关联键，不让模型选择影响开发、测试和审查。
    return {
        "status": "pending_evidence",
        "run": scope.run,
        "request_id": source.request_id,
        "cards": {i: card.partition(" ")[0] for i, card in enumerate(cards, 1)},
    }


def _finish(completion: Completion) -> dict[str, object]:
    thread, settings = _context()
    with open_samples() as store:
        snapshot = next(store.review_sources(settings.retention_days, completion.run))
        (batch,) = snapshot.runs
        if batch.outcome != _PENDING:
            raise ValueError("未找到待补旁路批次")
        item = desktop_candidate(batch)
        expected = desktop_request(thread, item.metadata["revision"], item.metadata["task"])
        if item.request_id != expected or completion.request_id != expected:
            raise ValueError("非本次任务")
        completion.evidence.check_usage(len(item.candidate["candidates"]))
        store.complete_desktop(
            snapshot,
            completion.evidence.model_dump(),
            settings.retention_days,
            errors=[e.model_dump() for e in completion.errors or []],
        )
        return {"status": "pending_review", "id": item.key}


def _report(report: ErrorReport) -> dict[str, object]:
    thread, settings = _context(report=True)
    revision = _revision()
    if not revision:
        raise ValueError("无法确认版本")
    request = desktop_request(thread, revision, report.task)
    source = ReportSource(
        **report.model_dump(),
        version=4,
        source="desktop_report",
        revision=revision,
        request_id=request,
    )
    with (
        request_context(request),
        desktop_capture(settings, request, source.model_dump_json()) as scope,
    ):
        scope.outcome = '{"status":"desktop_reported","label":"unverified"}'
    if scope.failed:
        raise RuntimeError("错误记录不完整")
    return {"status": "reported", "id": scope.run, "request_id": request}


def _incident(kind: str) -> dict[str, object]:
    """无日常样本的桌面错误只写固定事件，不读任务、聊天或工具内容。"""
    _context(report=True)
    try:
        configure_llm_logging(get_development_settings().logging)
        event = log_desktop_failure(kind)
    finally:
        shutdown_llm_logging()
    return {"status": "recorded", "event": event}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("action", choices=("start", "finish", "report", "incident"))
    parser.add_argument("--kind", choices=tuple(DESKTOP_FAILURES))
    args = parser.parse_args()
    action = args.action
    if bool(args.kind) != (action == "incident"):
        parser.error("仅 incident 需要指定 --kind")
    started = False
    try:
        if action == "incident":
            print(json.dumps(_incident(args.kind)))
            return
        raw = sys.stdin.buffer.read(16385)
        if len(raw) > 16384:
            raise ValueError("输入超限")
        data = parse_unique_json(raw.decode("utf-8-sig"))
        if action == "start":
            task = DesktopTask.model_validate(data)
            _context()
            started = True
            result = _start(task)
        elif action == "report":
            report = ErrorReport.model_validate(data)
            _context(report=True)
            started = True
            result = _report(report)
        else:
            completion = Completion.model_validate(data)
            _context()
            started = True
            result = _finish(completion)
    except Exception as error:
        if started:
            # 只记录失败事实，不重新采集。日志不可用也不改变原失败回执。
            try:
                _incident("capture")
            except Exception:
                print("desktop.incident_unconfirmed", file=sys.stderr)
        # 不输出验证异常、模型错误、输入正文或不确定的完成状态。
        print(
            json.dumps({"status": "unconfirmed", "action": action, "error": type(error).__name__})
        )
        raise SystemExit(1) from None
    print(json.dumps(result))


if __name__ == "__main__":
    main()
