"""开发角色标识及其静态提示词。项目资料在每次调用时注入。"""

from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType

from .prompts.backend_developer import BACKEND_DEVELOPER_PROMPT
from .prompts.code_reviewer import CODE_REVIEWER_PROMPT
from .prompts.frontend_developer import FRONTEND_DEVELOPER_PROMPT
from .prompts.project_manager import PROJECT_MANAGER_PROMPT
from .prompts.shared_rules import (
    COMMON_RULES,
    DEVELOPMENT_RULES,
    LOGGING_RULES,
    VERIFICATION_RULES,
)
from .prompts.test_engineer import TEST_ENGINEER_PROMPT


class Role(StrEnum):
    """开发 Agent 的稳定标识。"""

    PROJECT_MANAGER = "project_manager"
    BACKEND_DEVELOPER = "backend_developer"
    FRONTEND_DEVELOPER = "frontend_developer"
    TEST_ENGINEER = "test_engineer"
    CODE_REVIEWER = "code_reviewer"


def _compose_prompt(instructions: str, *rules: str) -> str:
    """保留角色身份作为首句，按职责追加适用的规则。"""
    return "\n\n".join((instructions, COMMON_RULES, *rules))


ROLE_PROMPTS: Mapping[Role, str] = MappingProxyType(
    {
        Role.PROJECT_MANAGER: _compose_prompt(PROJECT_MANAGER_PROMPT),
        Role.BACKEND_DEVELOPER: _compose_prompt(
            BACKEND_DEVELOPER_PROMPT, DEVELOPMENT_RULES, LOGGING_RULES, VERIFICATION_RULES
        ),
        Role.FRONTEND_DEVELOPER: _compose_prompt(
            FRONTEND_DEVELOPER_PROMPT, DEVELOPMENT_RULES, VERIFICATION_RULES
        ),
        Role.TEST_ENGINEER: _compose_prompt(
            TEST_ENGINEER_PROMPT, LOGGING_RULES, VERIFICATION_RULES
        ),
        Role.CODE_REVIEWER: _compose_prompt(
            CODE_REVIEWER_PROMPT, DEVELOPMENT_RULES, LOGGING_RULES, VERIFICATION_RULES
        ),
    }
)
