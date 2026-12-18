"""只在宿主新建的 GP 副本内，绑定一次原始题面和请求。"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt

from workbench.models.codex_model import evaluation_root
from workbench.tools.gp_workspace import GPWorkspace
from workbench.tools.retrieval_scope import public_task_scope

from .gp_case import GP_LIMIT_TASK, GP_TASK
from .swe_dataset import Task


class LimitDiagnostics(BaseModel):
    """GP-002 本次工作台请求的协作计量，未观测字段保留为空。"""

    model_config = ConfigDict(
        strict=True, extra="forbid", validate_assignment=True, hide_input_in_errors=True
    )
    manager_files: int | None = Field(default=None, ge=1, le=4)
    developer_files: int | None = Field(default=None, ge=1, le=4)
    manager_sources: int | None = Field(default=None, ge=0, le=4)
    developer_sources: int | None = Field(default=None, ge=0, le=4)
    first_gaps: NonNegativeInt | None = None
    final_gaps: NonNegativeInt | None = None
    independent_cases: NonNegativeInt | None = None
    developer_padding_fixes: NonNegativeInt | None = None
    tester_padding_fixes: NonNegativeInt | None = None
    review_limit: bool | None = None
    review_duplicate: bool | None = None
    review_clean: bool | None = None


@dataclass
class _Scope:
    root: Path
    provider: str
    task: Task
    request_id: str | None = None
    is_closed: bool = False
    workspace: GPWorkspace | None = None
    diagnostics: LimitDiagnostics = field(default_factory=LimitDiagnostics)
    coverage: tuple[str, ...] | None = None


_scope: ContextVar[_Scope | None] = ContextVar("gp_trial", default=None)


@contextmanager
def gp_trial(
    root: Path, provider: str, task: Task = GP_TASK, *, assist_padding: bool = False
) -> Iterator[None]:
    if _scope.get() is not None or root != evaluation_root() or provider not in ("codex", "gemma"):
        raise ValueError("GP 必须使用独立评测副本")
    if task not in (GP_TASK, GP_LIMIT_TASK):
        raise ValueError("未知 GP 题目")
    if type(assist_padding) is not bool or (
        assist_padding and (task != GP_LIMIT_TASK or provider != "gemma")
    ):
        raise ValueError("空白断言辅助仅适用于 GP-002 工作台 Gemma")
    with public_task_scope(root, task.prompt, task.requirement, task.production_paths):
        scope = _Scope(root, provider, task)
        if assist_padding:
            scope.diagnostics.developer_padding_fixes = 0
            scope.diagnostics.tester_padding_fixes = 0
        token = _scope.set(scope)
        try:
            yield
        finally:
            scope.is_closed = True
            scope.workspace = None
            scope.request_id = None
            _scope.reset(token)


def bind_gp_request(text: object, request_id: str, provider: str, *, execute: bool) -> bool:
    scope = _scope.get()
    if scope is None:
        return False
    if (
        scope.is_closed
        or not request_id
        or type(text) is not str
        or text != scope.task.prompt
        or execute is not True
        or scope.provider != provider
        or scope.request_id is not None
        or evaluation_root() != scope.root
    ):
        raise ValueError("GP 题面、授权或副本不匹配")
    scope.request_id = request_id
    return True


def gp_root(request_id: str, provider: str) -> Path | None:
    scope = _scope.get()
    if (
        scope is not None
        and request_id
        and scope.request_id == request_id
        and provider == scope.provider
        and scope.root == evaluation_root()
    ):
        return scope.root
    return None


def gp_task(request_id: str) -> Task | None:
    scope = _scope.get()
    return scope.task if scope and gp_root(request_id, "gemma") is not None else None


def gp_workspace(request_id: str, executable: str, guard: Callable[[], None]) -> GPWorkspace:
    scope = _scope.get()
    if scope is None or gp_root(request_id, "gemma") is None:
        raise ValueError("无法核对评测请求")
    if scope.workspace is None:
        scope.workspace = GPWorkspace(scope.root, executable, guard)
    return scope.workspace


def limit_scope(request_id: str) -> _Scope:
    scope = _scope.get()
    if scope is None or gp_task(request_id) != GP_LIMIT_TASK:
        raise ValueError("无法核对 GP-002 请求")
    return scope
