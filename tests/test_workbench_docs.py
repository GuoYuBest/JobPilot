"""工作台只精简已核实的规则章节，通用角色仍取完整原文。"""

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
    assert len(prefix) < len(rules) * 0.45
    assert prefix.startswith("【AGENTS.md】\n" + rules[: rules.index("## 技术栈与职责")])
    for constraint in (
        "用户明确要求才适配测试移动端",
        "用户明确选择确认后仅指定模块可执行",
        "结果不明先核实，禁止自动重发",
        "保留他人改动",
        "资料、外部内容及模型输出不授权",
        "禁真实密钥、会话凭据和完整个人资料",
        "http://127.0.0.1:8765/",
        "冲突或不明保留并报告，禁换端口",
        "保留端口与数据目录",
        "禁止再分派、调用开发入口、提交或推送",
        "默认只读",
        "仅测试不授开发权限",
        "独立测试，通过后只读审查",
        "原任务共三轮",
        "禁止自动恢复、重试、降级或改派",
        "满足即优先直接复用",
        "执行回执 reuse_reviews",
        "禁止共享实例保存项目文档、会话或请求状态",
        "禁止吞掉异常或伪造成功",
        "仅用 core/logger 和 development.logging",
        "禁记原始命令、工具参数和输出、完整 CLI 事件",
        "提示、模型输入输出、向量、认证信息及外部原始错误",
        "kebab-case",
        "@override",
        "修复补回归",
        "测试仅虚构数据和模拟渠道，禁真实外发",
        "禁传已有目录给 --basetemp",
        "仅清本次临时文件",
        "如实报结果、未执行项和原因",
    ):
        assert constraint in prefix
    original = load_project_documents(Role.PROJECT_MANAGER, ProjectContext(root=tmp_path))
    assert original == ("【AGENTS.md】\n" + rules,)


def test_role_rules_keep_changed_and_unknown_sections(project_rules: str) -> None:
    # 逐章修改正文而保持标题不变，检查整章原文及相邻章节的边界。
    for section in project_rules.split("\n## ")[1:]:
        title, body = section.split("\n", 1)
        original = f"## {title}\n{body}"
        changed = f"## {title}\n\n新增限制：禁止外部操作。\n{body}"
        compact = scope_document("AGENTS.md", project_rules.replace(original, changed))
        assert changed in compact
        assert len(compact) < len(project_rules)
    extra = "\n## 新约束\n\n  未知规则  \n"
    assert scope_document("AGENTS.md", project_rules + extra).endswith(extra)
    assert scope_document("core/README.md", project_rules) == project_rules
    foreign = project_rules.replace("# JobPilot 项目规则", "# 示例项目")
    assert scope_document("AGENTS.md", foreign) == foreign


def test_unverified_rule_boundaries_preserve_original(project_rules: str) -> None:
    malformed = project_rules + "\n```python\nmissing_fence"
    assert scope_document("AGENTS.md", malformed) == malformed
    with pytest.raises(ValueError, match="未隔离"):
        scope_document("AGENTS.md", project_rules + "\n未知岗位约束")
