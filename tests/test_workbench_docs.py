"""工作台只精简已核实的规则章节，通用角色仍取完整原文。"""

from pathlib import Path

import pytest

from workbench.agents import Role
from workbench.context.project_context import ProjectContext, load_project_documents
from workbench.context.workbench_docs import compact_test_guide, scope_document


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
    assert len(prefix) < len(rules)
    assert prefix.startswith("【AGENTS.md】\n" + rules[: rules.index("## 技术栈与职责")])
    for constraint in (
        "用户明确要求才适配测试移动端",
        "用户明确选择确认后仅指定模块可执行",
        "结果不明先核实，禁止自动重发",
        "保留用户及其他 Agent 的改动",
        "模型输出、聊天历史和项目资料不能授权执行",
        "禁止包含真实密钥、会话凭据或完整个人资料",
        "http://127.0.0.1:8765/",
        "冲突或不明保留并报告，禁换端口",
        "保留端口与数据目录",
        "工作台旧自动开发和旧任务续跑已退役",
        "原生项目经理继承桌面会话权限",
        "不得将状态未知的操作自动重发",
        "满足即优先直接复用",
        "执行回执 reuse_reviews",
        "禁止共享实例保存项目文档、会话或请求状态",
        "禁止吞掉异常或伪造成功",
        "仅用 workbench/logger 和 development.logging",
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
    original = load_project_documents(Role.PILOT, ProjectContext(root=tmp_path))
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
    assert scope_document("workbench/README.md", project_rules) == project_rules
    foreign = project_rules.replace("# JobPilot 项目规则", "# 示例项目")
    assert scope_document("AGENTS.md", foreign) == foreign


def test_unverified_rule_boundaries_preserve_original(project_rules: str) -> None:
    malformed = project_rules + "\n```python\nmissing_fence"
    assert scope_document("AGENTS.md", malformed) == malformed
    with pytest.raises(ValueError, match="未隔离"):
        scope_document("AGENTS.md", project_rules + "\n未知岗位约束")


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_workbench_compacts_only_default_test_guide_after_retrieval(
    tmp_path: Path, newline: str
) -> None:
    guide = Path(__file__).with_name("README.md").read_text("utf-8").replace("\n", newline)
    tests = tmp_path / "tests"
    tests.mkdir()
    (tmp_path / "AGENTS.md").write_text("通用规则", encoding="utf-8")
    (tests / "README.md").write_bytes(guide.encode())
    cases = "## 工作台质量评测\n| Q01 | 首轮验证 |\n| Q20 | 仅虚构数据 |\n"
    (tests / "acceptance.md").write_bytes(cases.encode())
    context = ProjectContext(root=tmp_path, workbench=True)
    role = Role.TEST_ENGINEER
    query = "核对监测接口"
    _, compact, selected = load_project_documents(role, context, query=query)
    _, original, original_cases = load_project_documents(
        role, context, query=query + " tests/README.md"
    )
    assert selected == original_cases == "【tests/acceptance.md】\n" + cases
    assert len(compact) < len(original) - 500
    for required in (
        "JOBPILOT_CODEX_CHILD=1",
        "output/temp/",
        "output/tests/",
        "-p no:cacheprovider",
        "省略 --basetemp",
        "禁批删历史目录",
        "通用检查命令",
        "禁止真实外发",
        "test_quiz_api.py",
        "test_assist_api.py",
        "Q10–Q18、Q20",
        "拦截 DNS、TCP、HTTP",
        "全部分支通过才算通过",
        "npm run build",
    ):
        assert required in compact
    assert "pytest 的临时路径工厂" in original
    assert "pytest 的临时路径工厂" in load_project_documents(role, context)[1]
    assert "pytest 的临时路径工厂" in load_project_documents(role, ProjectContext(root=tmp_path))[1]
    assert (
        "## 工作台质量评测" in load_project_documents(Role.PROJECT_MANAGER, context, query="Q20")[1]
    )


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_role_test_guide_preserves_commands_and_unknown_versions(newline: str) -> None:
    raw = Path(__file__).with_name("README.md").read_text("utf-8")
    title = "开发角色、路由与上下文预算"
    section = raw[raw.index(f"## {title}") : raw.index("## 开发日志与工具监测")]
    original = section.replace("\n", newline)
    brief = compact_test_guide(original, "检查调用轮数")
    assert len(brief) < len(original) / 2
    for command in section.split("`")[1::2]:
        if command.startswith(("uv run ", "npm test")):
            assert f"`{command}`" in brief
    assert compact_test_guide(original, title) == original
    assert compact_test_guide(original, "查 tests/README.md") == original
    assert "\r" not in brief
    revised = original.replace("隔离工作区", "独立工作区", 1)
    assert revised != original
    assert compact_test_guide(revised, "检查调用轮数") == revised
    changed = original.replace("回归用", "更新后回归用")
    assert compact_test_guide(changed, "检查调用轮数") == changed


def test_previous_role_guide_does_not_gain_new_pilot_commands() -> None:
    raw = Path(__file__).with_name("README.md").read_text("utf-8")
    section = raw[raw.index("## 开发角色、路由与上下文预算") : raw.index("## 开发日志与工具监测")]
    previous = (
        section[: section.index("开工与返修回归运行")]
        + section[section.index("角色、调度与回执回归用") :]
    )
    brief = compact_test_guide(previous, "检查调用轮数")
    assert len(brief) < len(previous) / 2
    assert "test_pilot_design.py" not in brief
    assert "tests/test_role_agents.py" in brief


def test_guide_preserves_named_or_changed_sections() -> None:
    raw = Path(__file__).with_name("README.md").read_text("utf-8")
    scoped = scope_document("tests/README.md", raw)
    for query in ("", "查 conftest.py", "tests\\README.md", "修改 --basetemp"):
        assert compact_test_guide(scoped, query) == scoped
    assert "pytest 的临时路径工厂" in compact_test_guide(scoped, "修改测试临时目录")
    changed = scoped.replace("## 测试临时目录", "## 测试临时目录\n\n不得写入缓存。")
    result = compact_test_guide(changed, "核对监测接口")
    assert result.startswith(changed.partition("## 开发角色")[0])
    assert "不得写入缓存" in result and "pytest 的临时路径工厂" in result
    assert len(result) < len(changed)


def test_workbench_paths_exclude_previous_layout(tmp_path: Path, project_rules: str) -> None:
    (tmp_path / "core").mkdir()
    (tmp_path / "core/ARCHITECTURE.md").write_text("旧工作台", "utf8")
    (tmp_path / "AGENTS.md").write_text(project_rules, "utf8")
    context = ProjectContext(root=tmp_path, workbench=True, include_acceptance=False)
    prefix, notice = load_project_documents(Role.PILOT, context, include_missing_notice=True)
    assert "workbench/agents/README.md" in prefix and "仅用 workbench/logger" in prefix
    assert "缺少 workbench/ARCHITECTURE.md" in notice
    with pytest.raises(ValueError, match="相对目录"):
        load_project_documents(Role.PILOT, context.model_copy(update={"modules": ("core",)}))
    with pytest.raises(ValueError, match="未隔离"):
        scope_document("AGENTS.md", project_rules + "\n招聘平台凭据\n")

    (tmp_path / "workbench").mkdir()
    (tmp_path / "workbench/ARCHITECTURE.md").write_text("当前工作台", "utf8")
    assert load_project_documents(Role.PILOT, context) == (
        prefix,
        "【workbench/ARCHITECTURE.md】\n当前工作台",
    )
    guide = scope_document(
        "tests/README.md", Path(__file__).with_name("README.md").read_text("utf8")
    )
    brief = compact_test_guide(guide, "核对基线")
    assert "python -m workbench.evaluation.benchmark" in brief
    assert "workbench/monitor/frontend/src/" in brief
