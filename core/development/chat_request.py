"""只接受宿主选取的当前需求和少量相关对话，权限和运行配置不属于消息。"""

from typing import Literal

from langchain_core.messages import AIMessage, HumanMessage
from pydantic import BaseModel, ConfigDict, Field


class ChatMessage(BaseModel):
    """历史只用于解释本轮指代，拒绝系统提示词、工具消息及其他参数。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=4096)

    def to_message(self) -> HumanMessage | AIMessage:
        if self.role == "user":
            return HumanMessage(content=self.content)
        return AIMessage(content=self.content)


class ChatRequest(BaseModel):
    """本次 Codex 对话的开发请求。历史默认留空，不读取或写入聊天存储。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)
    text: str
    history: tuple[ChatMessage, ...] = Field(default=(), max_length=4)

    def get_history(self) -> list[HumanMessage | AIMessage]:
        return [item.to_message() for item in self.history]
