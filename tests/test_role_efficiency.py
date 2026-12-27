"""验证工作台活跃角色的只读契约。"""

import json

import pytest

from workbench.agents import Role
from workbench.models.role_contract import build_role_contract


def test_pilot_contract_requires_only_the_decision_fields() -> None:
    instructions, schema = build_role_contract(
        Role.PILOT,
        None,
        can_write=False,
        standard_tools=False,
        fork=False,
        warm=False,
        single_development=False,
    )
    contract = json.loads(schema)
    assert sorted(contract["required"]) == ["action", "reason", "task_id"]
    assert contract["additionalProperties"] is False
    assert "禁止执行动作、调用工具或分派角色" in instructions


@pytest.mark.parametrize(
    ("phase", "can_write", "standard_tools", "fork", "warm", "single_development"),
    [
        ("document", False, False, False, False, False),
        (None, True, False, False, False, False),
        (None, False, True, False, False, False),
        (None, False, False, True, False, False),
        (None, False, False, False, True, False),
        (None, False, False, False, False, True),
    ],
)
def test_pilot_cannot_inherit_a_legacy_stage_or_tool_grant(
    phase: str | None,
    can_write: bool,
    standard_tools: bool,
    fork: bool,
    warm: bool,
    single_development: bool,
) -> None:
    with pytest.raises(ValueError, match="独立的只读决策"):
        build_role_contract(
            Role.PILOT,
            phase,
            can_write=can_write,
            standard_tools=standard_tools,
            fork=fork,
            warm=warm,
            single_development=single_development,
        )
