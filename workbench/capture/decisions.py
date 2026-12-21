"""仅为获准采集的决策保留原文。模型上下文不能访问样本库或请求会话。"""

import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import Context, ContextVar
from dataclasses import dataclass, field
from time import perf_counter
from typing import Final, Literal, get_args
from uuid import uuid4

from langchain_core.messages import AIMessage, BaseMessage, convert_to_openai_messages
from pydantic import ValidationError

from backend.config import get_assist_llm
from workbench.agents import Role
from workbench.logger.llm_log import current_call

from .session import CaptureSession, alias, current

type Stage = Literal["a", "b", "c", "d", "e", "de", "f", "g", "h", "i"]
type Kind = Literal["read", "diff", "test", "handoff"]
type Reason = Literal[
    "preflight",
    "service",
    "response",
    "model",
    "truncated",
    "empty",
    "unexpected",
    "json",
    "duplicate",
    "range",
    "schema",
    "unknown",
]
type Use = Literal["applied", "unused", "delivered", "reread", "rejected", "prepared", "reused"]
type Skip = Literal[
    "no_candidates", "no_history", "protected", "ineligible", "limit", "cache", "scope"
]
type Groups = Mapping[Role, Sequence[int]]

NO_OPTIONS: Final[Skip] = "no_candidates"


@dataclass(repr=False)
class _Progress:
    reference: str = ""
    lookup: Literal["skipped", "error", "miss", "matched", "provided"] = "skipped"
    capture_text: bool = False
    invoked: bool = False
    reason: Reason = "preflight"
    tokens: int | None = None
    messages: list[dict[str, str]] = field(default_factory=list)
    schema: dict[str, object] | None = None
    incomplete: bool = False


_progress = ContextVar[_Progress | None]("gemma_progress", default=None)
_latest = ContextVar[dict[str, tuple[str, str]] | None]("capture_last", default=None)


def isolated[**P, T](fn: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """保留原 Context 隔离，禁止将会话、回调或请求信息带入模型调用。"""
    ctx = Context()
    # 只允许本次首次调用继承决策。模型或计量回调内的重入不能续写外层答复。
    if (progress := _progress.get()) and not progress.invoked:
        ctx.run(_progress.set, progress)
    return ctx.run(fn, *args, **kwargs)


def pending_reference() -> str:
    """一次调用只允许借用当前决策的提示，不把宿主会话带入模型上下文。"""
    progress = _progress.get()
    return progress.reference if progress and not progress.invoked else ""


def invoking(
    messages: list[BaseMessage] | None = None, schema: dict[str, object] | None = None
) -> None:
    if progress := _progress.get():
        progress.invoked = True
        progress.reason = "service"
        if progress.capture_text and messages is not None:
            try:
                # 白名单只保留实际文本及角色，不转存调用元数据、参数或凭据。
                for message in convert_to_openai_messages(messages):
                    if not isinstance(message["content"], str):
                        raise ValueError("需要文本消息")
                    progress.messages.append(
                        {"role": message["role"], "content": message["content"]}
                    )
                if progress.reference and progress.messages[0]["content"].startswith(
                    progress.reference
                ):
                    progress.lookup = "provided"
                progress.schema = schema
            except Exception:
                progress.incomplete = True


def received(result: object) -> None:
    """在解析、校验和去除首尾空白之前保存实际文本，异常消息不当作答复。"""
    if progress := _progress.get():
        progress.reason = "response"
        if (
            progress.capture_text
            and isinstance(result, AIMessage)
            and isinstance(result.content, str)
        ):
            progress.messages.append({"role": "assistant", "content": result.content})


def check(reason: Reason, *, tokens: int | None = None) -> None:
    if progress := _progress.get():
        progress.reason = reason
        if type(tokens) is int and tokens >= 0:
            progress.tokens = tokens


def _enabled(stage: Stage) -> CaptureSession | None:
    scope = current()
    if (
        scope
        and stage in get_args(Stage.__value__)
        and all(getattr(scope.settings.stages, key) for key in stage)
    ):
        return scope
    return None


def _actor() -> dict[str, str]:
    call = current_call()
    if call and isinstance(call[0], Role):
        return {"role": call[0].value, "call": alias(call[1]), "agent_call_id": call[1]}
    return {}


def _ids(values: Sequence[int]) -> list[int]:
    if any(type(v) is not int or not 1 <= v <= 24 for v in values) or len(values) > 24:
        raise ValueError("无效采集编号")
    return list(values)


@dataclass(repr=False)
class Decision:
    key: str | None = None
    progress: _Progress = field(default_factory=_Progress)
    selected: dict[str, object] | None = None

    def choose(
        self,
        picks: Sequence[int] = (),
        *,
        groups: Groups | None = None,
        outputs: Sequence[str] = (),
    ) -> None:
        if not self.key or not (scope := current()):
            return
        try:
            self.selected = {"picks": _ids(picks)}
            if groups is not None:
                self.selected["groups"] = {
                    role.value: _ids(ids) for role, ids in groups.items() if isinstance(role, Role)
                }
            if outputs:
                self.selected["outputs"] = list(outputs)
                self.selected["output_lengths"] = [len(v) for v in outputs]
        except Exception:
            scope.warn()


def _finish(
    scope: CaptureSession | None, item: Decision, start: float, error: BaseException | None
) -> None:
    progress = item.progress
    try:
        if isinstance(error, ValidationError) and progress.reason == "schema":
            kinds = {e["type"] for e in error.errors(include_input=False, include_context=False)}
            if "json_invalid" in kinds:
                progress.reason = "json"
            elif kinds & {"less_than_equal", "greater_than_equal"}:
                progress.reason = "range"
        if not scope:
            return
        if progress.incomplete:
            scope.warn()
            return
        reason = progress.reason
        success = item.selected is not None and error is None
        scope.append(
            json.dumps(
                {
                    "event": "result",
                    "decision": item.key,
                    "called": progress.invoked,
                    "lookup": progress.lookup,
                    "status": "success" if success else "failed",
                    "reason": None
                    if success
                    else reason
                    if reason in get_args(Reason.__value__)
                    else "unknown",
                    "elapsed_ms": round((perf_counter() - start) * 1000),
                    "tokens": progress.tokens,
                    **(
                        {"messages": progress.messages, "schema": progress.schema}
                        if progress.messages
                        else {}
                    ),
                    **(item.selected if success and item.selected else {}),
                }
            )
        )
    except Exception:
        if scope:
            scope.warn()


@contextmanager
def decision(
    stage: Stage,
    candidates: Sequence[str] = (),
    *,
    subject: str = "",
    definitions: bool = False,
    kind: Kind | None = None,
    provided: Sequence[int] = (),
    originals: Sequence[str] | None = None,
) -> Iterator[Decision]:
    item = Decision()
    scope = _enabled(stage)
    if scope:
        item.progress.capture_text = True
        try:
            item.key = uuid4().hex
            model = get_assist_llm("summary" if stage == "i" else "retrieval").require_gemma()
            scope.append(
                json.dumps(
                    {
                        "event": "candidate",
                        "decision": item.key,
                        "stage": stage,
                        "model": model,
                        "kind": kind if kind in get_args(Kind.__value__) else None,
                        "subject": subject or None,
                        "candidates": list(candidates),
                        **({"originals": list(originals)} if originals is not None else {}),
                        "lengths": [len(value) for value in candidates],
                        **({"provided": _ids(provided)} if provided else {}),
                        "label": "unverified",
                        **_actor(),
                    }
                )
            )
            _latest.set({**(_latest.get() or {}), stage: (scope.run, item.key)})
        except Exception:
            scope.warn()
        if not scope.failed:
            try:
                from workbench.knowledge.gemma import is_eligible, select_reference

                if is_eligible(stage, scope.request_id, desktop=scope.desktop):
                    item.progress.reference = select_reference(
                        stage,
                        subject,
                        candidates,
                        scope.request_id,
                        desktop=scope.desktop,
                        definitions=definitions,
                    )
                    item.progress.lookup = "matched" if item.progress.reference else "miss"
            except Exception:
                item.progress.lookup = "error"
                from workbench.knowledge.runtime import _warn

                _warn()
    # 未授权的内层决策必须屏蔽外层进度。G/H 停采时仅跟踪选材失败类别和计量。
    token = _progress.set(item.progress if scope or stage in ("g", "h") else None)
    start = perf_counter()
    try:
        yield item
    except BaseException as exc:
        _finish(scope, item, start, exc)
        raise
    else:
        _finish(scope, item, start, None)
    finally:
        _progress.reset(token)


def latest(stage: Stage) -> str | None:
    scope = _enabled(stage)
    record = (_latest.get() or {}).get(stage)
    return record[1] if scope and record and record[0] == scope.run else None


def mark(
    key: str | None, action: Use, *, before: int | None = None, after: int | None = None
) -> None:
    if not key or not (scope := current()):
        return
    try:
        if (
            action in get_args(Use.__value__)
            and len(key) == 32
            and bytes.fromhex(key).hex() == key
            and all(x is None or (type(x) is int and x >= 0) for x in (before, after))
        ):
            scope.append(
                json.dumps(
                    {
                        "event": "use",
                        "decision": key,
                        "action": action,
                        "before": before,
                        "after": after,
                        **_actor(),
                    }
                )
            )
    except Exception:
        scope.warn()


def skip(stage: Stage, reason: Skip) -> None:
    if scope := _enabled(stage):
        try:
            if reason in get_args(Skip.__value__):
                scope.append(
                    json.dumps({"event": "skip", "stage": stage, "reason": reason, **_actor()})
                )
        except Exception:
            scope.warn()
