"""已退役的 GP 工作台角色入口。"""

from langchain_core.messages import BaseMessage
from langchain_core.outputs import ChatResult

from backend.config import DevelopmentSettings
from workbench.agents import Role
from workbench.workflow.intent.task_state import ModelInputError


def run_gp_role(
    settings: DevelopmentSettings, role: Role | None, request_id: str, messages: list[BaseMessage]
) -> ChatResult:
    """在解析任务和调用本机模型前拒绝旧 GP 工作台角色。"""
    raise ModelInputError("旧工作台角色的 GP 运行已退役")
