"""检查角色提示中的自检边界与交接证据要求。"""

from workbench.agents.prompts.project_manager import REQUIREMENT_RULES
from workbench.agents.prompts.shared_rules import SELF_CHECK_RULES
from workbench.agents.role_prompts import Role, role_instructions
from workbench.context.project_context import ProjectContext, load_project_documents


def test_only_developers_receive_limited_self_check_guidance() -> None:
    for role in Role:
        is_developer = role in (Role.BACKEND_DEVELOPER, Role.FRONTEND_DEVELOPER)
        for phase in (None, "document", "breakdown", "task", "repair", "test", "review"):
            prompt = role_instructions(role, phase)
            assert prompt.count(SELF_CHECK_RULES) == int(is_developer)
    assert "首个补丁前对照验收与反例" in SELF_CHECK_RULES
    assert "核实目标原文、已有约束和调用方类型" in SELF_CHECK_RULES
    assert "摘录不全只补查缺口，不猜省略行" in SELF_CHECK_RULES
    assert "相关实现和必要用例合为最小完整补丁" in SELF_CHECK_RULES
    assert "按诊断和实际差异区分代码、参数及环境问题" in SELF_CHECK_RULES
    assert "只修已定位的本项缺陷，不放宽断言或类型检查" in SELF_CHECK_RULES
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


def test_verified_workbench_rules_only_reduce_repeated_shared_instructions() -> None:
    context = ProjectContext(
        workbench=True, modules=(), include_architecture=False, include_acceptance=False
    )
    rules = load_project_documents(Role.PROJECT_MANAGER, context)[0].replace("\r\n", "\n")
    for role, phase in (
        (Role.PROJECT_MANAGER, "document"),
        (Role.PROJECT_MANAGER, "breakdown"),
        (Role.BACKEND_DEVELOPER, "task"),
        (Role.FRONTEND_DEVELOPER, "repair"),
        (Role.TEST_ENGINEER, "test"),
        (Role.CODE_REVIEWER, "review"),
    ):
        original = role_instructions(role, phase)
        concise = role_instructions(role, phase, workbench_rules=rules)
        assert len(concise) < len(original)
        assert original.split("\n\n")[1] in concise
        assert "修改或测试须宿主本次明确授权" in concise
        assert "无执行证据不得声称已操作" in concise
        assert ("CRITICAL" in original) == ("CRITICAL" in concise)
        assert (
            role_instructions(role, phase, workbench_rules=rules.replace("\n", "\r\n")) == concise
        )
        for other in (
            rules.replace("禁止重复或改名转发", "规则变更"),
            rules.partition("## 日志规则")[0],
            rules + "\n## 未核实的新增章节\n",
        ):
            assert role_instructions(role, phase, workbench_rules=other) == original
        assert role_instructions(role, None, workbench_rules=rules) == role_instructions(role, None)
