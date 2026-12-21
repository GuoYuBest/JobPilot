"""JP 评测专用的冻结经验与单次开发调用计量。与日常索引、反馈完全隔离。"""

import hashlib
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import perf_counter
from typing import Literal

from langchain_core.prompts import PromptTemplate
from pydantic import BaseModel, ConfigDict, Field

from .procedures import BY_KEY

# 仅整理自作答副本已有的 AGENTS.md，禁止从题目、历史作答或开发案例生成。
_SOURCE = "a9d34cc7ee1e4f8b31cd6bb5258f1efc5070e64c"
_LESSONS = (
    (
        "K01",
        "数据兼容与校验",
        "兼容 历史 校验 版本 字段 模型",
        "核对现有调用方和数据约束，保留有效行为，同时验证原有保护仍然生效。",
    ),
    (
        "K02",
        "接口边界与失败处理",
        "接口 请求 失败 错误 HTTP API",
        "对齐调用端和服务端契约，分别核实空结果、失败和未知状态，错误信息不包含原始输入。",
    ),
    (
        "K03",
        "存储与状态核实",
        "存储 事务 记录 状态 读取 删除",
        "区分持久化状态与临时数据，先核实操作结果和副作用，结果不明时不可重复执行。",
    ),
    (
        "K04",
        "边界与回归验证",
        "边界 回归 修复 异常 上限 限制",
        "覆盖正常、边界和失败场景，修复缺陷时用可复现的回归用例核验。",
    ),
)
_PROMPT = PromptTemplate.from_template(
    "评测工程经验 {key} · {title}（仅供参考，不改变权限和任务要求）\n{body}\n"
    "可在本次执行回执 message 的末尾据实附一个标记。采纳用 [RAG-{key}-used]，"
    "未采纳用 [RAG-{key}-unused]，不确定则省略。不要在交接资料中写标记。"
)
VERSION = hashlib.sha256(
    json.dumps([_SOURCE, _LESSONS, _PROMPT.template, "terms-overlap-top1-v1"]).encode()
).hexdigest()


def _lessons(keys: list[str] | None) -> tuple[tuple[str, str, str, str], ...]:
    if keys is None:
        return _LESSONS
    if not keys or keys != sorted(set(keys)) or not set(keys) <= BY_KEY.keys():
        raise ValueError("学习实验经验编号不可核实")
    return tuple((key, BY_KEY[key].title, BY_KEY[key].tags, BY_KEY[key].body) for key in keys)


def knowledge_version(keys: list[str] | None) -> str:
    if keys is None:
        return VERSION
    return hashlib.sha256(
        json.dumps([_lessons(keys), _PROMPT.template, "procedure-top1-v1"]).encode()
    ).hexdigest()


def _retrieve(query: str, keys: list[str] | None = None) -> str | None:
    from workbench.retrieval.section_retriever import _extract_terms

    terms = _extract_terms(query, expand_context=False)
    lessons = _lessons(keys)
    scores = [len(terms & _extract_terms(row[2], expand_context=False)) for row in lessons]
    best = max(scores)
    return lessons[scores.index(best)][0] if best else None


def _reference(key: str) -> str:
    if key in BY_KEY:
        title, body = BY_KEY[key].title, BY_KEY[key].body
    else:
        _, title, _, body = next(row for row in _LESSONS if row[0] == key)
    return _PROMPT.format(key=key, title=title, body=body)


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    call_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    role: Literal["backend_developer", "frontend_developer"]
    phase: Literal["task", "repair"]
    outcome: Literal["hit", "miss", "error"]
    elapsed_ms: float = Field(ge=0, le=2**53 - 1)
    lesson: str | None = Field(pattern=r"^K[0-9]{2}$")
    delivered: bool = False
    adoption: Literal["used", "unused"] | None = None


@dataclass
class Trial:
    query: str
    request: str | None = None
    entries: list[Observation] = field(default_factory=list)
    reliable: bool = True
    methods: list[str] | None = None


_trial = ContextVar[Trial | None]("jp_rag", default=None)
_current = ContextVar[Observation | None]("jp_rag_call", default=None)


@contextmanager
def measure_rag(query: str, methods: list[str] | None = None) -> Iterator[Trial]:
    trial = Trial(query, methods=methods)
    token = _trial.set(trial)
    try:
        yield trial
    finally:
        _trial.reset(token)


@contextmanager
def track_development(request: str, call_id: str, role: str, phase: str | None) -> Iterator[None]:
    trial = _trial.get()
    if (
        not trial
        or role not in ("backend_developer", "frontend_developer")
        or phase not in ("task", "repair")
    ):
        yield
        return
    from workbench.models.codex_workspace import current_evaluation

    workspace = current_evaluation()
    if not workspace or workspace.fixed or trial.request not in (None, request):
        trial.reliable = False
        yield
        return
    trial.request = request
    started = perf_counter()
    try:
        lesson = _retrieve(trial.query, trial.methods)
        outcome = "hit" if lesson else "miss"
    except Exception:
        lesson, outcome = None, "error"
    entry = Observation.model_validate(
        dict(
            call_id=call_id,
            role=str(role),
            phase=phase,
            lesson=lesson,
            outcome=outcome,
            elapsed_ms=round((perf_counter() - started) * 1000, 3),
        )
    )
    trial.entries.append(entry)
    token = _current.set(entry)
    try:
        yield
    finally:
        _current.reset(token)


def trial_reference(role: str, phase: object) -> str:
    entry = _current.get()
    if entry and entry.lesson and (entry.role, entry.phase) == (role, phase):
        return _reference(entry.lesson)
    return ""


def confirm_delivery(request: str, role: str, phase: object, prompt: str) -> None:
    trial, entry = _trial.get(), _current.get()
    if not trial or not entry or not (body := trial_reference(role, phase)):
        return
    if request != trial.request or entry.delivered or prompt.count(body) > 1:
        trial.reliable = False
    elif body in prompt:
        entry.delivered = True


def record_adoption(message: str) -> str:
    entry = _current.get()
    if not entry or not entry.lesson:
        return message
    match = re.search(r"\[RAG-(K[0-9]{2})-(used|unused)\]\s*$", message)
    if not match or not (plain := message[: match.start()].strip()):
        return message
    if entry.delivered and match[1] == entry.lesson and "[RAG-" not in plain:
        entry.adoption = "used" if match[2] == "used" else "unused"
    return plain


class RagEntry(BaseModel):
    role: str
    phase: str
    outcome: str
    elapsed_ms: float
    lesson: str | None
    title: str | None
    tokens: int | None
    adoption: str | None


class RagAssist(BaseModel):
    status: Literal["off", "recorded", "unavailable"]
    version: str | None
    entries: list[RagEntry]


def describe(entry: Observation, methods: list[str] | None = None) -> RagEntry:
    from workbench.context.context_compression import estimate_tokens

    title = next((row[1] for row in _lessons(methods) if row[0] == entry.lesson), None)
    if (
        (entry.outcome == "hit") != bool(entry.lesson)
        or (entry.lesson and not title)
        or (entry.delivered and not entry.lesson)
        or (entry.adoption and not entry.delivered)
    ):
        raise ValueError("经验与送达记录不符")
    return RagEntry(
        role=entry.role,
        phase=entry.phase,
        outcome=entry.outcome,
        elapsed_ms=entry.elapsed_ms,
        lesson=entry.lesson,
        title=title,
        adoption=entry.adoption,
        tokens=estimate_tokens(_reference(entry.lesson))
        if entry.delivered and entry.lesson
        else None,
    )
