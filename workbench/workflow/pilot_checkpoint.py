"""研发图的宿主交接。只持久化安全的路由，不序列化输入、凭据或有副作用的调用。"""

import hashlib
import json
import sqlite3
from contextlib import closing
from contextvars import Context
from typing import TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from . import task_store
from .pilot_submissions import get_pilot_owner
from .task_store import TaskConflictError
from .workspace_write import _lock_workspace

# 一个阶段只允许恢复到指定操作。审批与普通返修分开，具体凭据仍由原宿主事务核验。
_ACTIONS = {
    "manager": ("review_plan",),
    "approved": ("develop",),
    "developing": ("submit",),
    "revising": ("submit",),
    "preflight": ("verify",),
    "tester": ("verify",),
    "review": ("verify", "revise_tests"),
    "repair": ("repair",),
    "manual_approval": ("approve_repair",),
    "delivery": ("verify", "deliver"),
}


class _Handoff(TypedDict):
    phase: str
    binding: str
    action: str


def _wait(state: _Handoff) -> _Handoff:
    action = interrupt(state["phase"])
    if action not in _ACTIONS[state["phase"]]:
        raise TaskConflictError("恢复操作与原阶段不符")
    return {**state, "action": action}


def _build_handoff() -> StateGraph[_Handoff]:
    graph = StateGraph(_Handoff)
    graph.add_node("handoff", _wait)
    graph.add_edge(START, "handoff")
    graph.add_edge("handoff", END)
    return graph


_HANDOFF = _build_handoff()


def _transition(binding: str, phase: str, action: str | None, resume_id: str | None) -> str:
    path = task_store._get_task_path().with_suffix(".graph.sqlite3")
    task_store._check_task_path(path)
    config: RunnableConfig = {"configurable": {"thread_id": binding}}
    # 不与任务库共用连接或事务，不在锁内执行检查或模型。跨进程只串行化短暂的读改写。
    with (
        _lock_workspace("pilot-checkpoints"),
        closing(sqlite3.connect(path, check_same_thread=False)) as connection,
    ):
        saver = SqliteSaver(connection, serde=JsonPlusSerializer(allowed_msgpack_modules=[]))
        graph = _HANDOFF.compile(checkpointer=saver)
        snapshot = graph.get_state(config)
        if not snapshot.next:
            if resume_id is not None:
                raise TaskConflictError("原交接等待点已变化，请回查原任务")
            # 新阶段和旧任务迁入只按已核实的原记录建立等待，不续跑历史操作。
            graph.invoke(
                _Handoff(phase=phase, binding=binding, action=""), config, durability="sync"
            )
            snapshot = graph.get_state(config)
        if (
            snapshot.next != ("handoff",)
            or snapshot.values != _Handoff(phase=phase, binding=binding, action="")
            or len(snapshot.interrupts) != 1
            or snapshot.interrupts[0].value != phase
        ):
            raise TaskConflictError("交接检查点与原任务不符，须核实原调用")
        interrupt_id = snapshot.interrupts[0].id
        if resume_id is None:
            return interrupt_id
        if resume_id != interrupt_id or action is None:
            raise TaskConflictError("原交接等待点已变化，请回查原任务")
        result = graph.invoke(Command(resume={resume_id: action}), config, durability="sync")
        if result.get("action") != action or result.get("binding") != binding:
            raise TaskConflictError("交接未确认，须回查原任务")
        return interrupt_id


def route_handoff(
    task_id: str,
    submission_id: str,
    phase: str,
    evidence: tuple[object, ...],
    action: str | None,
    *,
    resume_id: str | None = None,
) -> str | None:
    """执行前只核对路由并取原中断编号。宿主签收后才能按此编号恢复。"""
    if action is not None and action not in _ACTIONS.get(phase, ()):
        raise TaskConflictError("当前阶段不允许该事件，请回查原任务")
    if phase not in _ACTIONS:
        return None
    identity = (get_pilot_owner(), submission_id, task_id, phase, evidence)
    binding = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    try:
        # 不继承上层图的 metadata、回调或 checkpointer。
        return Context().run(_transition, binding, phase, action, resume_id)
    except TaskConflictError:
        raise
    except Exception as exc:
        raise TaskConflictError("交接检查点不可用，须回查原任务") from exc
