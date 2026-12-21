"""本机开发请求的采集边界。未启用、未知来源及评测不打开样本库。"""

import hashlib
import json
import logging
import os
import re
import subprocess
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from backend.config.settings import CaptureSettings
from workbench.logger import is_current_request, log_event
from workbench.logger.llm_log import request_incidents

from . import sample_store

if TYPE_CHECKING:
    from workbench.workflow.delivery import DeliveryReceipt
    from workbench.workflow.intent.task_state import TaskState

_trusted = ContextVar("capture_cli", default=False)
_active = ContextVar["CaptureSession | None"]("capture_session", default=None)


@contextmanager
def development_cli() -> Iterator[None]:
    """仅由实际 CLI 宿主绑定。请求正文、命令参数和模型均不能打开此标志。"""
    token = _trusted.set(True)
    try:
        yield
    finally:
        _trusted.reset(token)


def alias(value: str) -> str:
    return hashlib.sha256(("jobpilot/capture/v1/" + value).encode()).hexdigest()[:32]


def _revision() -> str | None:
    try:
        revision = (
            subprocess.run(
                ["git", "rev-parse", "--verify", "HEAD"],
                cwd=Path(__file__).resolve().parents[2],
                env={k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")},
                timeout=2,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=True,
            )
            .stdout.decode("ascii")
            .strip()
        )
        if re.fullmatch("[a-f0-9]{40,64}", revision):
            return revision
    except (OSError, subprocess.SubprocessError, UnicodeError):
        pass
    return None


@dataclass(repr=False)
class CaptureSession:
    settings: CaptureSettings
    request_id: str
    run: str = field(default_factory=lambda: uuid4().hex)
    resources: ExitStack = field(default_factory=ExitStack)
    store: sample_store.SampleStore | None = None
    desktop: bool = False
    failed: bool = False
    outcome: str = '{"status":"interrupted","label":"unverified"}'

    def warn(self) -> None:
        # 只标记隔离状态，等原请求的结束事件及监测检查完成后再告警。
        self.failed = True

    def begin(
        self, *, resume: bool, chat: bool, build: str | None, task: str | None = None
    ) -> None:
        try:
            if resume and not sample_store._get_sample_path().exists():
                return
            store = self.resources.enter_context(sample_store.open_samples())
            metadata = json.dumps(
                {
                    "version": 2,
                    "request_id": self.request_id,
                    "task": task,
                    "source": "resume" if resume else "chat" if chat else "manual",
                    "build": build if build and re.fullmatch("[a-f0-9]{16}", build) else None,
                    "revision": _revision(),
                    "stages": self.settings.stages.model_dump(),
                }
            )
            if store.begin(
                alias(self.request_id),
                self.run,
                resume=resume,
                retention_days=self.settings.retention_days,
                metadata=metadata,
            ):
                self.store = store
        except Exception:
            self.warn()

    def append(self, payload: str) -> None:
        if self.store and not self.failed:
            try:
                self.store.append(self.run, payload)
            except Exception:
                self.warn()

    def finalize(
        self,
        status: str,
        state: "TaskState | None",
        start: int,
        *,
        delivery: "DeliveryReceipt | None" = None,
    ) -> None:
        """最终入口状态与角色回执分开记录。未核验的候选永远不自动赋分。"""
        if not self.store or self.failed:
            return
        try:
            from .feedback import project_feedback

            allowed = {
                "routed",
                "clarify",
                "unsupported",
                "unavailable",
                "error",
                "cancelled",
                "cancel_requested",
                "delivery_confirmed",
            }
            self.outcome = json.dumps(
                {
                    "status": status if status in allowed else "unknown",
                    "label": "unverified",
                    "task_status": state.status if state else None,
                    "stop_reason": state.stop_reason if state else None,
                    "delivery": delivery.model_dump(
                        include={"revision", "commit_id", "checked_ids"}
                    )
                    if delivery
                    else None,
                    "feedback": project_feedback(state, start=start) if state else None,
                    "incidents": request_incidents(self.request_id),
                }
            )
        except Exception:
            self.warn()

    def close(self) -> None:
        try:
            with self.resources:
                if self.store:
                    store, self.store = self.store, None
                    store.finish(
                        self.run,
                        self.outcome
                        if not self.failed
                        else '{"status":"incomplete","label":"unverified"}',
                    )
        except Exception:
            self.warn()
        if self.failed:
            try:
                log_event("capture.failed", "采集不完整，禁止用作训练依据", level=logging.WARNING)
            except Exception:
                # 监测本身不可用时同样不能覆盖原任务的结果。
                return


def current() -> CaptureSession | None:
    scope = _active.get()
    if scope and scope.store and not scope.failed and is_current_request(scope.request_id):
        return scope
    return None


@contextmanager
def desktop_capture(
    settings: CaptureSettings, request_id: str, metadata: str
) -> Iterator[CaptureSession]:
    """桌面旁路独占一个不可恢复的批次，不借用工作台 CLI 的来源。"""
    if not is_current_request(request_id) or _active.get() or not settings.enabled:
        raise ValueError("旁路请求上下文不符")
    scope = CaptureSession(settings, request_id, desktop=True)
    token = _active.set(scope)
    try:
        store = scope.resources.enter_context(sample_store.open_samples())
        if not store.begin(
            alias(request_id),
            scope.run,
            resume=False,
            retention_days=settings.retention_days,
            metadata=metadata,
        ):
            raise ValueError("重复的旁路请求")
        scope.store = store
        yield scope
    finally:
        _active.reset(token)
        scope.close()


@contextmanager
def capture_request(
    settings: CaptureSettings, request_id: str, *, resume: bool, excluded: bool
) -> Iterator[CaptureSession | None]:
    scope = None
    if (
        settings.enabled
        and not excluded
        and (_trusted.get() or resume)
        and any(settings.stages.model_dump().values())
        and is_current_request(request_id)
    ):
        scope = CaptureSession(settings, request_id)
    token = _active.set(scope)
    source = _trusted.set(False)
    try:
        yield scope
    finally:
        _trusted.reset(source)
        _active.reset(token)
        if scope:
            scope.close()
