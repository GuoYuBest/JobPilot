"""只接受宿主选取的当前需求和少量相关对话，权限和运行配置不属于消息。"""

from typing import Annotated, Literal

from langchain_core.messages import AIMessage, HumanMessage
from pydantic import BaseModel, ConfigDict, Field

ContextId = Annotated[str, Field(strict=True, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}$")]


class ChatMessage(BaseModel):
    """历史只用于解释本轮指代，拒绝系统提示词、工具消息及其他参数。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=4096)

    def to_message(self) -> HumanMessage | AIMessage:
        if self.role == "user":
            return HumanMessage(content=self.content)
        return AIMessage(content=self.content)


class _ChatPayload(BaseModel):
    """标准输入只允许本轮原话和少量上文，不能选择其他会话。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)
    text: str = Field(repr=False)
    history: tuple[ChatMessage, ...] = Field(default=(), max_length=4, repr=False)


class ChatRequest(_ChatPayload):
    """可信宿主构造的请求。会话编号独立于用户消息、请求编号和授权。"""

    session_id: ContextId | None = Field(default=None, repr=False, exclude_if=lambda v: v is None)

    @classmethod
    def from_host(cls, payload: str, *, session_id: str | None) -> "ChatRequest":
        """先校验不可信的 JSON 消息，再绑定宿主确认的会话。"""
        chat = _ChatPayload.model_validate_json(payload)
        return cls(text=chat.text, history=chat.history, session_id=session_id)

    def get_history(self) -> list[HumanMessage | AIMessage]:
        return [item.to_message() for item in self.history]
