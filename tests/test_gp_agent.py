"""旧 GP 调用在接触模型或工作区前被拒绝。"""

import pytest
from langchain_core.messages import HumanMessage

from backend.config import DevelopmentSettings
from workbench.agents import Role
from workbench.evaluation.gp_agent import run_gp_role
from workbench.workflow.intent.task_state import ModelInputError


@pytest.mark.parametrize(
    "role", [None, Role.PROJECT_MANAGER, Role.BACKEND_DEVELOPER, Role.TEST_ENGINEER]
)
def test_gp_role_execution_is_retired(role: Role | None) -> None:
    settings = DevelopmentSettings(enabled=True, allow_writes=True, standard_tools=True)
    with pytest.raises(ModelInputError, match="旧工作台角色的 GP 运行已退役"):
        run_gp_role(settings, role, "0" * 32, [HumanMessage(content="旧评测题面")])
