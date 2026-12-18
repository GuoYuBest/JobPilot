"""开发角色注册表。每个角色的路由信息和静态提示词在此统一维护。"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from hashlib import sha256
from types import MappingProxyType

from .prompts.backend_developer import BACKEND_DEVELOPER_PROMPT
from .prompts.code_reviewer import CODE_REVIEWER_PROMPT
from .prompts.frontend_developer import FRONTEND_DEVELOPER_PROMPT
from .prompts.project_manager import BREAKDOWN_PROMPT, DOCUMENT_PROMPT, PROJECT_MANAGER_PROMPT
from .prompts.shared_rules import (
    COMMON_RULES,
    DEVELOPMENT_RULES,
    LOGGING_RULES,
    VERIFICATION_RULES,
    WORKBENCH_RULES,
)
from .prompts.test_engineer import TEST_ENGINEER_PROMPT


class Role(StrEnum):
    """开发 Agent 的稳定标识。"""

    PROJECT_MANAGER = "project_manager"
    BACKEND_DEVELOPER = "backend_developer"
    FRONTEND_DEVELOPER = "frontend_developer"
    TEST_ENGINEER = "test_engineer"
    CODE_REVIEWER = "code_reviewer"


@dataclass(frozen=True, slots=True)
class RoleDefinition:
    """能力标识和职责简介供意图识别使用，完整提示词仅供对应角色使用。"""

    prompt: str = field(repr=False)
    capability: str
    description: str
    can_execute: bool = False


def _compose_prompt(instructions: str, *rules: str) -> str:
    """公共约束在前，再按职责加入角色身份和适用规则。"""
    return "\n\n".join((COMMON_RULES, instructions, *rules))


ROLE_REGISTRY: Mapping[Role, RoleDefinition] = MappingProxyType(
    {
        Role.PROJECT_MANAGER: RoleDefinition(
            prompt=_compose_prompt(PROJECT_MANAGER_PROMPT),
            capability="requirements",
            description="项目经理负责软件需求分析、拆分、优先级和验收标准，不接收无法归类的请求。",
        ),
        Role.BACKEND_DEVELOPER: RoleDefinition(
            prompt=_compose_prompt(
                BACKEND_DEVELOPER_PROMPT, DEVELOPMENT_RULES, LOGGING_RULES, VERIFICATION_RULES
            ),
            capability="backend",
            description="后端开发工程师负责服务接口、业务逻辑、数据库和模型集成的设计与实现。",
            can_execute=True,
        ),
        Role.FRONTEND_DEVELOPER: RoleDefinition(
            prompt=_compose_prompt(
                FRONTEND_DEVELOPER_PROMPT, DEVELOPMENT_RULES, VERIFICATION_RULES
            ),
            capability="frontend",
            description="前端开发工程师负责网页、组件、交互和接口对接，不承接 Logo 等品牌设计。",
            can_execute=True,
        ),
        Role.TEST_ENGINEER: RoleDefinition(
            prompt=_compose_prompt(TEST_ENGINEER_PROMPT, LOGGING_RULES, VERIFICATION_RULES),
            capability="testing",
            description="测试工程师负责测试方案、用例、测试代码和测试执行，根据记录分析缺陷。",
            can_execute=True,
        ),
        Role.CODE_REVIEWER: RoleDefinition(
            prompt=_compose_prompt(
                CODE_REVIEWER_PROMPT, DEVELOPMENT_RULES, LOGGING_RULES, VERIFICATION_RULES
            ),
            capability="review",
            description="代码审查员只读审查提供的代码和改动，指出质量、规范与回归风险。",
        ),
    }
)

ROLE_PROMPTS: Mapping[Role, str] = MappingProxyType(
    {role: definition.prompt for role, definition in ROLE_REGISTRY.items()}
)


# 前言原样保留。核对所有精简章节和通用指令原文，防止将新要求误判为已有内容。
_RULE_COVERAGE_SHA256 = {
    "d57616c973ece529d8e637b5397cdcb094fd3015bc508db6d41079f911b1582f",
    "6e3626540e4cc8590f44495c9a797a809f93faf10ec229d2dede7c3cd104592b",
}


def role_instructions(role: Role, phase: str | None, *, workbench_rules: str = "") -> str:
    """按宿主阶段选用指令，仅在根规则已完整覆盖时缩短重复的共享段。"""
    prompt = ROLE_PROMPTS[role]
    if role is Role.PROJECT_MANAGER:
        if phase == "document":
            prompt = _compose_prompt(DOCUMENT_PROMPT)
        elif phase == "breakdown":
            prompt = _compose_prompt(BREAKDOWN_PROMPT)
    if phase not in ("document", "breakdown", "task", "repair", "test", "review"):
        return prompt
    rules = workbench_rules.replace("\r\n", "\n")
    if not rules.startswith("【AGENTS.md】\n# JobPilot 项目规则\n"):
        return prompt
    sections = rules.partition("\n## ")[2]
    coverage = "\0".join((sections, *WORKBENCH_RULES))
    if sha256(coverage.encode()).hexdigest() not in _RULE_COVERAGE_SHA256:
        return prompt
    return "\n\n".join(WORKBENCH_RULES.get(part, part) for part in prompt.split("\n\n"))
