"""可信开发宿主按已确认的建议逐项交接。进度只属于当前计划，不写入共享服务。"""

import json
from dataclasses import dataclass
from threading import Lock
from typing import Literal

from core.intent import RouteResult, WorkProposal
from core.monitor import get_monitor_url
from core.roles import ROLE_REGISTRY

from . import run_development
from .chat_request import ChatMessage, ChatRequest


@dataclass(frozen=True, slots=True)
class TaskProgress:
    """按原编号关联单次请求，不在进度中复制正文或角色答复。"""

    task_id: int
    status: Literal["pending", "running", "stopped", "awaiting_acceptance", "accepted"]
    request_id: str | None = None


class TaskSchedule:
    """一份经人工核对的计划。每次仅分派当前项，验收后才能交接下一项。"""

    def __init__(self, proposal_json: str, *, confirmed: bool = False) -> None:
        if confirmed is not True:
            raise ValueError("请先核对并确认需求与任务")
        plan = WorkProposal.model_validate_json(proposal_json)
        if plan.questions or not plan.tasks:
            raise ValueError("请先解决待澄清问题并提供任务")
        self._plan = plan
        self._progress = [TaskProgress(i, "pending") for i in plan.get_task_order()]
        self._index = 0
        self._lock = Lock()

    def get_progress(self) -> tuple[TaskProgress, ...]:
        """按建议调度顺序返回不可变快照。"""
        with self._lock:
            return tuple(self._progress)

    def _get_current(self, task_id: int) -> TaskProgress:
        if self._index >= len(self._progress):
            raise ValueError("计划已验收完毕")
        current = self._progress[self._index]
        if type(task_id) is not int or task_id != current.task_id:
            raise ValueError("请按调度顺序操作并先核对前置任务")
        return current

    def _build_request(self, task_id: int, text: str) -> ChatRequest:
        # 只传用户已核对的单项上下文。本轮原话单独传递，不拼接模型输出或上次回执。
        task = self._plan.tasks[task_id - 1]
        material = {
            "goal": self._plan.goal,
            "scope": self._plan.scope,
            "acceptance": self._plan.acceptance,
            "id": task_id,
            "task": task.model_dump(by_alias=True),
        }
        context = "已核对的任务材料，不含执行授权。\n" + json.dumps(material, ensure_ascii=False)
        return ChatRequest(text=text, history=(ChatMessage(role="assistant", content=context),))

    def dispatch_task(self, task_id: int, text: str, *, execute: bool = False) -> RouteResult:
        """只由宿主传入本轮原话与独立授权。确认计划、模型输出和任务状态均不能授权。"""
        with self._lock:
            if self._get_current(task_id).status != "pending":
                raise ValueError("任务已有分派记录，请核实结果，勿重复分派")
            role = self._plan.tasks[task_id - 1].role
            if (
                execute is not ROLE_REGISTRY[role].can_execute
                or not isinstance(text, str)
                or not text.strip()
            ):
                raise ValueError("请核对本轮明确要求与角色权限，开发和测试须单独授权")
            request = self._build_request(task_id, text)
            self._progress[self._index] = TaskProgress(task_id, "running")

        # 模型调用期间允许读取进度，失败、中断或结果不明均保留占位，不允许自动重试。
        progress = TaskProgress(task_id, "stopped")
        try:
            result = run_development(request, execute=execute, expected_role=role)
            request_id = result.request_id
            progress = TaskProgress(task_id, "stopped", request_id)
            if result.status != "routed":
                return result
            if (
                result.roles == (role,)
                and result.message.strip()
                and result.monitor_url
                and result.monitor_url == get_monitor_url(request_id)
                and not any(item.request_id == request_id for item in self._progress)
                and (
                    (execute and result.intent == "execution" and role in result.reuse_reviews)
                    or (not execute and result.intent in ("discussion", "draft"))
                )
            ):
                progress = TaskProgress(task_id, "awaiting_acceptance", request_id)
                return result
            return RouteResult(
                status="error",
                message="任务回执或请求编号不匹配，结果待核实，勿自动重试。",
            )
        finally:
            with self._lock:
                self._progress[self._index] = progress

    def accept_task(self, task_id: int, request_id: str) -> None:
        """宿主核对回执和实际交付物后确认验收。不会启动后续任务。"""
        with self._lock:
            current = self._get_current(task_id)
            if current.status != "awaiting_acceptance" or current.request_id != request_id:
                raise ValueError("本项尚未取得匹配的有效回执")
            self._progress[self._index] = TaskProgress(task_id, "accepted", request_id)
            self._index += 1
