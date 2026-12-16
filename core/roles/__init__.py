"""开发角色、系统提示词和 LangChain Agent 入口。"""

from .project_context import ProjectContext
from .role_agents import get_agent
from .role_prompts import ROLE_PROMPTS, ROLE_REGISTRY, Role, RoleDefinition

__all__ = ["ROLE_PROMPTS", "ROLE_REGISTRY", "ProjectContext", "Role", "RoleDefinition", "get_agent"]
