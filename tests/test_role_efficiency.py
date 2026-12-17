"""检查角色提示中的自检边界与交接证据要求。"""

from core.roles.prompts.project_manager import REQUIREMENT_RULES
from core.roles.prompts.shared_rules import SELF_CHECK_RULES
from core.roles.role_prompts import Role, role_instructions


def test_only_developers_receive_limited_self_check_guidance() -> None:
    for role in Role:
        is_developer = role in (Role.BACKEND_DEVELOPER, Role.FRONTEND_DEVELOPER)
        for phase in (None, "document", "breakdown", "task", "repair", "test", "review"):
            prompt = role_instructions(role, phase)
            assert prompt.count(SELF_CHECK_RULES) == int(is_developer)
    assert "同次自检已确认个别检查用错参数" in SELF_CHECK_RULES
    assert "代码、环境、依赖和范围未变" in SELF_CHECK_RULES
    assert "只补失败和未执行项" in SELF_CHECK_RULES
    assert "结果未知不重试" in SELF_CHECK_RULES
    assert "自检不替代独立测试，返修后全部重测" in SELF_CHECK_RULES


def test_concise_reports_preserve_independent_evidence() -> None:
    assert "等价输入合列并写清每项预期" in REQUIREMENT_RULES
    for role in Role:
        prompt = role_instructions(role, None)
        assert "已核实路径和符号" in prompt
        assert "各字段保留所需证据，摘要不复述明细" in prompt
        assert "无执行证据不得声称已操作" in prompt
    assert "实际运行并全部通过" in role_instructions(Role.TEST_ENGINEER, "test")
    assert "不得执行修复、运行测试" in role_instructions(Role.CODE_REVIEWER, "review")
