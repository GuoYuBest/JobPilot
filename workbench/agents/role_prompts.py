"""开发角色注册表。每个角色的路由信息和静态提示词在此统一维护。"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from hashlib import sha256
from types import MappingProxyType

from .prompts.backend_developer import BACKEND_DEVELOPER_PROMPT
from .prompts.code_reviewer import CODE_REVIEWER_PROMPT
from .prompts.frontend_developer import FRONTEND_DEVELOPER_PROMPT
from .prompts.pilot import PILOT_PROMPT
from .prompts.project_manager import (
    BREAKDOWN_PROMPT,
    DOCUMENT_PROMPT,
    PROJECT_MANAGER_PROMPT,
    SIMPLE_PLANNING_PROMPT,
)
from .prompts.shared_rules import (
    CODE_QUALITY_RULES,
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
    PILOT = "pilot"


@dataclass(frozen=True, slots=True)
class RoleDefinition:
    """集中定义角色的公开信息和内部路由及提示配置。"""

    prompt: str = field(repr=False)
    capability: str
    description: str
    name: str
    can_execute: bool = False
    is_routable: bool = True


def _compose_prompt(instructions: str, *rules: str) -> str:
    """公共约束在前，再按职责加入角色身份和适用规则。"""
    return "\n\n".join((COMMON_RULES, CODE_QUALITY_RULES, instructions, *rules))


ROLE_REGISTRY: Mapping[Role, RoleDefinition] = MappingProxyType(
    {
        Role.PROJECT_MANAGER: RoleDefinition(
            prompt=_compose_prompt(PROJECT_MANAGER_PROMPT),
            capability="requirements",
            name="项目经理",
            description="项目经理负责软件需求分析、拆分、优先级和验收标准，不接收无法归类的请求。",
        ),
        Role.BACKEND_DEVELOPER: RoleDefinition(
            prompt=_compose_prompt(
                BACKEND_DEVELOPER_PROMPT, DEVELOPMENT_RULES, LOGGING_RULES, VERIFICATION_RULES
            ),
            capability="backend",
            name="后端开发工程师",
            description="后端开发工程师负责服务接口、业务逻辑、数据库和模型集成的设计与实现。",
            can_execute=True,
        ),
        Role.FRONTEND_DEVELOPER: RoleDefinition(
            prompt=_compose_prompt(
                FRONTEND_DEVELOPER_PROMPT, DEVELOPMENT_RULES, VERIFICATION_RULES
            ),
            capability="frontend",
            name="前端开发工程师",
            description="前端开发工程师负责网页、组件、交互和接口对接，不承接 Logo 等品牌设计。",
            can_execute=True,
        ),
        Role.TEST_ENGINEER: RoleDefinition(
            prompt=_compose_prompt(TEST_ENGINEER_PROMPT, LOGGING_RULES, VERIFICATION_RULES),
            capability="testing",
            name="测试工程师",
            description="测试工程师负责测试方案、用例、测试代码和测试执行，根据记录分析缺陷。",
            can_execute=True,
        ),
        Role.CODE_REVIEWER: RoleDefinition(
            prompt=_compose_prompt(
                CODE_REVIEWER_PROMPT, DEVELOPMENT_RULES, LOGGING_RULES, VERIFICATION_RULES
            ),
            capability="review",
            name="代码审查员",
            description="代码审查员只读审查提供的代码和改动，指出质量、规范与回归风险。",
        ),
        Role.PILOT: RoleDefinition(
            prompt=_compose_prompt(PILOT_PROMPT),
            capability="coordination",
            name="主 Agent（Pilot）",
            description="根据宿主提供的任务状态与已核实证据，给出只读流程建议。",
            is_routable=False,
        ),
    }
)

ROLE_PROMPTS: Mapping[Role, str] = MappingProxyType(
    {role: definition.prompt for role, definition in ROLE_REGISTRY.items()}
)
ROUTABLE_ROLES = tuple(role for role, definition in ROLE_REGISTRY.items() if definition.is_routable)


# 前言原样保留。核对所有精简章节和通用指令原文，防止将新要求误判为已有内容。
_RULE_COVERAGE_SHA256 = "895fbbedd08071cf022c9fd2c55c96d8bc6fe43bc6a58548e0479d14c36a1f58"


def role_instructions(
    role: Role, phase: str | None, *, workbench_rules: str = "", simple_planning: bool = False
) -> str:
    """按宿主阶段选用指令，仅在根规则已完整覆盖时缩短重复的共享段。"""
    prompt = ROLE_PROMPTS[role]
    if role is Role.PROJECT_MANAGER:
        if phase == "document":
            prompt = _compose_prompt(SIMPLE_PLANNING_PROMPT if simple_planning else DOCUMENT_PROMPT)
        elif phase == "breakdown":
            prompt = _compose_prompt(BREAKDOWN_PROMPT)
    if phase not in ("document", "breakdown", "task", "repair", "test", "review"):
        return prompt
    rules = workbench_rules.replace("\r\n", "\n")
    if not rules.startswith("【AGENTS.md】\n# JobPilot 项目规则\n"):
        return prompt
    sections = rules.partition("\n## ")[2]
    coverage = "\0".join((sections, *WORKBENCH_RULES))
    if sha256(coverage.encode()).hexdigest() != _RULE_COVERAGE_SHA256:
        return prompt
    return "\n\n".join(WORKBENCH_RULES.get(part, part) for part in prompt.split("\n\n"))
