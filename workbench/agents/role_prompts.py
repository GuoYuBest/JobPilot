"""活跃角色与旧任务记录使用的角色身份。"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType

from .prompts.pilot import PILOT_PROMPT
from .prompts.shared_rules import CODE_QUALITY_RULES, COMMON_RULES


class Role(StrEnum):
    """持久记录沿用原角色编号，活跃角色由注册表决定。"""

    PROJECT_MANAGER = "project_manager"
    BACKEND_DEVELOPER = "backend_developer"
    FRONTEND_DEVELOPER = "frontend_developer"
    TEST_ENGINEER = "test_engineer"
    CODE_REVIEWER = "code_reviewer"
    PILOT = "pilot"


LEGACY_ROLE_CAPABILITIES: Mapping[Role, str] = MappingProxyType(
    {
        Role.PROJECT_MANAGER: "requirements",
        Role.BACKEND_DEVELOPER: "backend",
        Role.FRONTEND_DEVELOPER: "frontend",
        Role.TEST_ENGINEER: "testing",
        Role.CODE_REVIEWER: "review",
    }
)
LEGACY_ROLES = tuple(LEGACY_ROLE_CAPABILITIES)


@dataclass(frozen=True, slots=True)
class RoleDefinition:
    prompt: str = field(repr=False)
    capability: str
    description: str
    name: str
    can_execute: bool = False
    is_routable: bool = False


ROLE_REGISTRY: Mapping[Role, RoleDefinition] = MappingProxyType(
    {
        Role.PILOT: RoleDefinition(
            prompt="\n\n".join((COMMON_RULES, CODE_QUALITY_RULES, PILOT_PROMPT)),
            capability="coordination",
            name="主 Agent（Pilot）",
            description="根据宿主提供的任务状态与已核实证据，给出只读流程建议。",
        ),
    }
)

ROLE_PROMPTS: Mapping[Role, str] = MappingProxyType(
    {role: definition.prompt for role, definition in ROLE_REGISTRY.items()}
)
