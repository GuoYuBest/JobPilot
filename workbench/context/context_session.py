"""开发对话只复用本轮开始前已经完整答复的历史。"""

from collections.abc import Callable, Sequence

from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    convert_to_messages,
    messages_equal_ignoring_ids,
)

from workbench.workflow.chat_request import ChatRequest
from workbench.workflow.intent.task_state import TaskCancelledError, TaskPersistenceError
from workbench.workflow.task_store import TaskConflictError

from .context_store import ContextMessage, ContextStore


class ContextPersistenceError(TaskPersistenceError):
    """原文无法核实，不能继续调用或自动重试。"""


def _append_turn(
    history: list[HumanMessage | AIMessage],
    turn: Sequence[ContextMessage],
    *,
    explicit_count: int,
) -> None:
    """宿主可能再次附带最近的问答。只消除交界处完全相同的上文，保留重复提问。"""
    messages: list[HumanMessage | AIMessage] = []
    for message in convert_to_messages(
        {"id": m.message_id, "role": m.role, "content": m.content} for m in turn
    ):
        if not isinstance(message, HumanMessage | AIMessage):
            raise ContextPersistenceError("会话中存在不允许的消息类型")
        messages.append(message)
    for size in range(min(len(history), explicit_count), 0, -1):
        if messages_equal_ignoring_ids(history[-size:], messages[:size]):
            history.extend(messages[size:])
            return
    history.extend(messages)


def load_chat_history(
    store: ContextStore, chat: ChatRequest, request_id: str, *, is_resume: bool
) -> list[HumanMessage | AIMessage]:
    """先整批固化本轮输入。恢复沿用这批原文的位置，不接收以后完成的请求。"""
    if store.session_id != chat.session_id:
        raise ContextPersistenceError("未绑定当前会话")
    try:
        inputs = [(item.role, item.content) for item in chat.history]
        inputs.append(("user", chat.text))
        if not is_resume:
            # 批次按请求和位置唯一，重复提交由原文表拒绝，不覆盖此前的输入。
            store.save_messages(
                [
                    ContextMessage(
                        request_id=request_id,
                        message_id=f"{request_id}.input.{position}",
                        role=role,
                        content=content,
                    )
                    for position, (role, content) in enumerate(inputs)
                ]
            )
        records = store.list_messages()
        turns: dict[str, list[ContextMessage]] = {}
        for index, item in enumerate(records):
            if item.request_id == request_id:
                current = records[index : index + len(inputs)]
                if [(m.role, m.content) for m in current if m.request_id == request_id] != inputs:
                    raise ContextPersistenceError("会话原文与原任务不符")
                break
            turns.setdefault(item.request_id, []).append(item)
        else:
            raise ContextPersistenceError("未找到本轮会话原文")
    except (TaskConflictError, TaskPersistenceError, ValueError) as error:
        raise ContextPersistenceError("无法核实开发会话原文") from error

    history: list[HumanMessage | AIMessage] = []
    for turn in turns.values():
        # 每批输入以本轮 user 收尾，只有已确认的最终答复可以结束一轮。
        if len(turn) >= 2 and turn[-2].role == "user" and turn[-1].role == "assistant":
            _append_turn(history, turn, explicit_count=len(turn) - 2)
    _append_turn(history, current[:-1], explicit_count=len(chat.history))
    return history


def save_chat_reply(
    store: ContextStore,
    request_id: str,
    reply: str,
    *,
    before_commit: Callable[[], None] | None = None,
) -> None:
    """仅保存宿主已确认的最终答复，不保存分类输出、工具事件和内部任务材料。"""
    try:
        store.save_messages(
            [
                ContextMessage(
                    request_id=request_id,
                    message_id=f"{request_id}.reply",
                    role="assistant",
                    content=reply,
                )
            ],
            before_commit=before_commit,
        )
    except TaskCancelledError:
        raise
    except (TaskConflictError, TaskPersistenceError, ValueError) as error:
        raise ContextPersistenceError("开发会话答复保存结果待核实") from error
