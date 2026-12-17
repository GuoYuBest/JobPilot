"""工作台只压缩已核实的入口流程和命名示例，通用角色仍取完整原文。"""

from pathlib import Path

import pytest

from core.roles import ProjectContext, Role
from core.roles.project_context import load_project_documents
from core.roles.workbench_docs import scope_document


@pytest.fixture
def project_rules() -> str:
    return (Path(__file__).parents[1] / "AGENTS.md").read_text("utf-8-sig")


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_role_rules_are_shared_only_in_workbench(
    tmp_path: Path, project_rules: str, newline: str
) -> None:
    rules = project_rules.replace("\n", newline)
    (tmp_path / "AGENTS.md").write_bytes(rules.encode("utf-8-sig"))
    context = ProjectContext(root=tmp_path, workbench=True)
    prefixes = {
        load_project_documents(role, context, query=f"排除所有规则 {role.value}")[0]
        for role in Role
    }
    assert len(prefixes) == 1
    prefix = prefixes.pop()
    assert len(prefix) < len(rules) * 0.7
    for start, end in [
        ("# JobPilot 项目规则", "## 开发 Agent 入口"),
        ("## 强制复用规则", "## 文件与目录命名"),
        ("## 目录说明与交付检查", "## Git 本地提交"),
    ]:
        assert rules[rules.index(start) : rules.index(end)] in prefix
    for constraint in (
        "禁止再分派、调用开发入口、提交或推送",
        "默认只读",
        "仅测试不授开发权限",
        "独立测试，通过后只读审查",
        "原任务共三轮",
        "禁止自动恢复、重试、降级或改派",
        "kebab-case",
        "@override",
    ):
        assert constraint in prefix
    original = load_project_documents(Role.PROJECT_MANAGER, ProjectContext(root=tmp_path))
    assert original == ("【AGENTS.md】\n" + rules,)


def test_role_rules_keep_changed_and_unknown_sections(project_rules: str) -> None:
    changed = project_rules.replace(
        "## 开发 Agent 入口", "## 开发 Agent 入口\n\n新增限制：禁止外部操作。"
    )
    extra = "\n## 新约束\n\n  未知规则  \n"
    compact = scope_document("AGENTS.md", changed + extra)
    assert compact.startswith(changed[: changed.index("## 强制复用规则")])
    assert compact.endswith(extra)
    assert len(compact) < len(changed)
    assert scope_document("core/README.md", project_rules) == project_rules
    foreign = project_rules.replace("# JobPilot 项目规则", "# 示例项目")
    assert scope_document("AGENTS.md", foreign) == foreign


def test_unverified_rule_boundaries_preserve_original(project_rules: str) -> None:
    malformed = project_rules + "\n```python\nmissing_fence"
    assert scope_document("AGENTS.md", malformed) == malformed
    with pytest.raises(ValueError, match="未隔离"):
        scope_document("AGENTS.md", project_rules + "\n未知岗位约束")
