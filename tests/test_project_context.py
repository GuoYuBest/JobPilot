from pathlib import Path
from unittest.mock import patch

import pytest
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.runnables.config import set_config_context

from workbench.agents import Role
from workbench.agents.role_agents import get_agent
from workbench.context.project_context import (
    ProjectContext,
    load_project_context,
    load_project_documents,
)
from workbench.retrieval.project_ranking import retrieval_session


def test_role_defaults_and_explicit_document_selection(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("项目约定", encoding="utf-8-sig")
    (tmp_path / "ARCHITECTURE.md").write_text("项目架构", encoding="utf-8")
    for module in ("frontend", "backend", "tests"):
        (tmp_path / module).mkdir()
        (tmp_path / module / "README.md").write_text(f"{module} 约定", encoding="utf-8")
    (tmp_path / "tests/acceptance.md").write_text("业务验收", encoding="utf-8")
    default = ProjectContext(root=tmp_path)
    for role in Role:
        documents = load_project_context(role, default)
        assert "项目约定" in documents and "\ufeff" not in documents
        assert "项目架构" in documents
        assert ("业务验收" in documents) == (role in {Role.TEST_ENGINEER, Role.PROJECT_MANAGER})
        assert ("frontend 约定" in documents) == (role == Role.FRONTEND_DEVELOPER)
        assert ("backend 约定" in documents) == (role == Role.BACKEND_DEVELOPER)
        assert ("tests 约定" in documents) == (role == Role.TEST_ENGINEER)

    selected = ProjectContext(
        root=tmp_path,
        modules=("backend", "backend"),
        include_architecture=False,
        include_acceptance=False,
    )
    documents = load_project_context(Role.TEST_ENGINEER, selected)
    assert documents.count("backend 约定") == 1 and "tests 约定" not in documents
    assert "项目架构" not in documents and "业务验收" not in documents


@pytest.mark.parametrize("options", [{"root": ""}, {"root": "relative"}, {"modules": "backend"}])
def test_invalid_context_cannot_default_to_working_directory(options: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        ProjectContext.model_validate(options)


def test_explicit_documents_must_exist(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("规则", encoding="utf-8")
    for context in (
        ProjectContext(root=tmp_path, modules=("missing",)),
        ProjectContext(root=tmp_path, include_acceptance=True),
    ):
        with pytest.raises(FileNotFoundError):
            load_project_context(Role.CODE_REVIEWER, context)


def test_redirected_module_document_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("规则", encoding="utf-8")
    context = ProjectContext(root=tmp_path, modules=("linked",))
    resolve = Path.resolve

    def resolve_path(path: Path, strict: bool = False) -> Path:
        # 模拟链接的真实目标，兼容无创建符号链接权限的 Windows 环境。
        if path.name == "README.md":
            return tmp_path.parent / "README.md"
        return resolve(path, strict=strict)

    with patch.object(Path, "resolve", resolve_path), pytest.raises(ValueError, match="重定向"):
        load_project_context(Role.BACKEND_DEVELOPER, context)


def test_invalid_project_documents_never_reach_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("workbench.agents.role_agents._agents", {})
    model = FakeListChatModel(responses=["无调用预期"])
    agent = get_agent(Role.CODE_REVIEWER, model)
    rules = tmp_path / "AGENTS.md"
    with patch.object(FakeListChatModel, "invoke") as invoke:
        for text, modules in (
            ("规则", ("../outside",)),
            ("规则", (str(tmp_path),)),
            ("规则", (".git",)),
            ("  \n", ()),
            ("a" * (64 * 1024 + 1), ()),
        ):
            rules.write_text(text, encoding="utf-8")
            context = ProjectContext(root=tmp_path, modules=modules)
            with pytest.raises(ValueError):
                agent.invoke({"messages": [{"role": "user", "content": "审查"}]}, context=context)
        invoke.assert_not_called()


@pytest.fixture
def mixed_context(tmp_path: Path) -> ProjectContext:
    """给真实工作台资料添加虚构业务章节，验证混合项目的排除和交叉引用。"""
    root = tmp_path / "mixed"
    (root / "tests").mkdir(parents=True)
    project = Path(__file__).resolve().parents[1]
    for path in ("AGENTS.md", "ARCHITECTURE.md", "tests/README.md", "tests/acceptance.md"):
        text = (project / path).read_text(encoding="utf-8-sig")
        if path == "tests/README.md":
            text += (
                "\n## 业务验收清单\n\n| 编号 | 主题 |\n| --- | --- |\n"
                "| J01 | 岗位收集 |\n| G01–G02 | 问候词 |\n| A01 | 一键投递 |\n"
            )
        elif path == "tests/acceptance.md":
            text = text.replace(
                "## 开发上下文离线验收",
                "## 岗位收集\n| J01 | 模拟岗位 |\n\n"
                "## 问候词\n| G01 | 草稿一 |\n| G02 | 草稿二 |\n\n"
                "## 一键投递\n| A01 | 模拟回执 |\n\n## 开发上下文离线验收",
            )
            text += "\n## 渠道验收记录\n\n模拟渠道\n"
        (root / path).write_text(text, encoding="utf-8", newline="\n")
    return ProjectContext(root=root)


@pytest.mark.parametrize(
    "query",
    [
        "独立测试上下文压缩",
        "验证 context_compression.py 的 Token 预算",
        "上下文按需检索，排除无关岗位、问候及投递章节。",
        "上下文按需检索，岗位、问候和投递等无关章节被排除。",
        "验证上下文压缩，排除原任务人工决策",
        "验证上下文按需检索时岗位、问候和投递等无关章节被排除。",
        "验证上下文预算；确保岗位、问候和投递等无关业务章节不会被召回到结果中。",
        "验证上下文压缩，排除：岗位、问候和投递等无关章节",
        "排除岗位、问候、投递，但保留上下文压缩验收。",
        "不应加载岗位、问候或投递章节,验证会话摘要。",
        "上下文压缩\n岗位、问候和投递章节不应出现\n核对 C01–C09",
        "核对上下文压缩，问候词不应纳入检索结果",
        "核对上下文压缩，岗位、问候和投递等无关章节不应纳入最终上下文",
        "核对上下文压缩，不能把岗位收集、问候词和一键投递加入结果",
        "核对上下文压缩，岗位收集、问候词和一键投递不应加入最终输入",
        "核对上下文压缩，排除岗位、问候和投递，见[验收清单](tests/acceptance.md#开发上下文离线验收)",
        "核对上下文压缩，见[条件](tests/acceptance.md#开发上下文离线验收)",
        "核对上下文压缩，不再加载岗位、问候和投递等无关章节",
        "核对上下文压缩，岗位、问候和投递等无关章节不再加载",
        "上下文压缩不使用向量库，不增加检索模型调用。",
    ],
)
def test_context_task_keeps_complete_acceptance_and_dependencies(
    query: str, mixed_context: ProjectContext
) -> None:
    context = mixed_context
    docs = load_project_context(Role.TEST_ENGINEER, context, query=query)
    rules = (context.root / "AGENTS.md").read_bytes().decode("utf-8-sig")
    cases = (context.root / "tests/acceptance.md").read_bytes().decode("utf-8-sig")
    required = cases[cases.index("## 开发上下文离线验收") : cases.index("## 渠道验收记录")]
    assert docs.startswith("【AGENTS.md】\n" + rules)
    assert "【tests/README.md】" in docs and "## 通用检查命令" in docs
    assert "【tests/acceptance.md】" in docs and required in docs
    assert "| C09 |" in docs and "| D10 |" in docs
    for heading in ("岗位收集", "问候词", "一键投递", "业务验收清单"):
        assert f"## {heading}" not in docs


@pytest.mark.parametrize(
    "query",
    [
        "岗位、问候和投递等无关章节被排除",
        "排除：岗位、问候和投递等无关章节",
        "本次排除岗位、问候和投递等无关章节",
        "那你帮我优化一下\n岗位、问候和投递等无关章节被排除",
        "岗位、问候和投递等无关章节不应进入最终输入",
        "不能将岗位、问候和投递等无关章节纳入结果",
        "不需要加载岗位、问候和投递等无关章节",
    ],
)
def test_exclusion_only_keeps_unnamed_chapters(
    tmp_path: Path, query: str, mixed_context: ProjectContext
) -> None:
    # 没有正向主题时不能推断其他章节也无关，例如业务验收清单和渠道验收记录。
    context = mixed_context
    docs = load_project_context(Role.TEST_ENGINEER, context, query=query)
    for heading in ("岗位收集", "问候词", "一键投递"):
        assert f"## {heading}" not in docs
    assert "## 业务验收清单" in docs and "## 通用检查命令" in docs
    cases = (context.root / "tests/acceptance.md").read_bytes().decode("utf-8-sig")
    assert cases[cases.index("## 开发上下文离线验收") :] in docs

    (tmp_path / "AGENTS.md").write_text("项目规则", encoding="utf-8")
    (tmp_path / "ARCHITECTURE.md").write_text(
        "## 岗位收集\n非目标\n## 账本章节\n未点名\n## 投递安全规则\n必保",
        encoding="utf-8",
    )
    docs = load_project_context(Role.TEST_ENGINEER, ProjectContext(root=tmp_path), query=query)
    assert "未点名" in docs and "必保" in docs and "非目标" not in docs


@pytest.mark.parametrize(
    "query",
    [
        "不应出现问候词",
        "问候词不应出现",
        "问候词不应出现在最终上下文中",
        "问候词不应出现于检索结果中",
        "不应纳入问候词",
        "不应纳入问候词检索结果",
        "问候词不应纳入检索结果中",
        "不应加入问候词",
        "问候词不应加入最终输入",
        "不再加载问候词",
        "问候词不再加载",
    ],
)
def test_single_exclusion_keeps_other_acceptance_sections(
    query: str, mixed_context: ProjectContext
) -> None:
    context = mixed_context
    docs = load_project_context(Role.TEST_ENGINEER, context, query=query)
    cases = (context.root / "tests/acceptance.md").read_bytes().decode("utf-8-sig")
    expected = cases[: cases.index("## 问候词")] + cases[cases.index("## 一键投递") :]
    assert "【tests/acceptance.md】\n" + expected in docs


@pytest.mark.parametrize("reference", ["G01", "G02", "[清单](acceptance.md#问候词)"])
def test_case_reference_does_not_expand_other_rows_of_overview(
    reference: str, mixed_context: ProjectContext
) -> None:
    context = mixed_context
    query = f"核对上下文压缩，保留 {reference}，排除岗位收集和一键投递"
    docs = load_project_context(Role.TEST_ENGINEER, context, query=query)
    cases = (context.root / "tests/acceptance.md").read_bytes().decode("utf-8-sig")
    assert cases[cases.index("## 问候词") : cases.index("## 一键投递")] in docs
    assert cases[cases.index("## 开发上下文离线验收") : cases.index("## 渠道验收记录")] in docs
    assert "## 业务验收清单" not in docs
    assert "## 岗位收集" not in docs and "## 一键投递" not in docs


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("验证岗位收集，排除问候词", {"岗位收集"}),
        ("验证岗位收集，问候词不应进入最终输入", {"岗位收集"}),
        ("验证岗位收集，问候词不应纳入结果", {"岗位收集"}),
        ("验证岗位收集时问候词不应进入最终输入", {"岗位收集"}),
        ("验证岗位收集，不能将问候词纳入结果", {"岗位收集"}),
        ("验证岗位收集时问候词不应加入最终输入", {"岗位收集"}),
        ("核对上下文压缩，加入问候词", {"问候词"}),
        ("验证岗位收集，不需要加载问候词", {"岗位收集"}),
        ("验证岗位收集把问候词排除", {"岗位收集"}),
        ("验证岗位收集，问候词被排除", {"岗位收集"}),
        ("问候词被排除后保留岗位收集", {"岗位收集"}),
        ("排除问候词但仍要验证岗位收集", {"岗位收集"}),
        ("验证岗位收集，排除岗位收集的无关示例", {"岗位收集"}),
        ("核对上下文压缩，不允许删除投递防重规则", {"投递防重"}),
        ("核对上下文压缩，不能将投递防重规则删除", {"投递防重"}),
        ("核对上下文压缩，不得排除投递防重规则", {"投递防重"}),
        ("核对上下文压缩，投递防重规则不应被排除", {"投递防重"}),
        ("核对上下文压缩，排除问候词但仍需 G01", {"问候词"}),
        ("核对上下文压缩，排除问候词 G01", {"问候词"}),
        ("核对上下文压缩，排除[草稿](acceptance.md#问候词)", {"问候词"}),
        ("验证岗位收集排除[草稿](acceptance.md#问候词)", {"岗位收集", "问候词"}),
        ("核对上下文压缩，保留[岗位收集](acceptance.md#问候词)", {"问候词"}),
        ("核对上下文压缩，保留[G01](acceptance.md#投递防重)", {"问候词", "投递防重"}),
        ("核对上下文压缩，见[条件](#未闭合\n验证岗位收集(原文)", {"岗位收集"}),
    ],
)
def test_exclusions_do_not_hide_requirements_or_explicit_cases(
    tmp_path: Path, query: str, expected: set[str]
) -> None:
    (tmp_path / "AGENTS.md").write_text("项目规则", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/acceptance.md").write_text(
        "# 验收\n## 岗位收集\n| J01 | 岗位 |\n## 问候词\n| G01 | 草稿 |\n"
        "## 投递防重\n| A01 | 防重 |\n## 上下文压缩\n| C01 | 原文 |\n",
        encoding="utf-8",
    )
    docs = load_project_context(Role.TEST_ENGINEER, ProjectContext(root=tmp_path), query=query)
    assert {h for h in ("岗位收集", "问候词", "投递防重") if f"## {h}" in docs} == expected
    assert ("| C01 | 原文 |" in docs) == ("上下文" in query)


def test_task_retrieves_whole_sections_with_sources_inside_selected_files(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_bytes(b"  # Rules\r\n## All\r\n  mandatory  \r\n")
    (tmp_path / "ARCHITECTURE.md").write_text(
        "# 架构\n## 跨模块约束\n共享连接\n## 计费\n[关联](ledger/README.md#账本)\n"
        "## 库存\n非目标架构\n",
        encoding="utf-8",
    )
    module = tmp_path / "ledger"
    module.mkdir()
    table = "### 结算\r\n\r\n|  姓名 | 条件 |  \r\n| --- | --- |\r\n|  甲 | <5 & >0 |\r\n"
    code = "```md\r\n## 伪标题\r\n  条件\t说明  \r\n```\r\n"
    (module / "README.md").write_bytes(
        (
            "# 财务\r\n说明\r\n## 账本\r\n" + table + code + "另查 X12\r\n## 其他\r\n无关条目"
        ).encode()
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/acceptance.md").write_text(
        "# 验收\n## 冲正\n| X12 | 参见 Y34 |\n## 重算\n| Y34 | 参见 X12 |\n## 其他\n无关条目",
        encoding="utf-8",
    )
    context = ProjectContext(root=tmp_path, modules=("ledger", "ledger"), include_acceptance=True)
    docs = load_project_context(Role.CODE_REVIEWER, context, query="审查计费")
    assert "  # Rules\r\n## All\r\n  mandatory  \r\n" in docs
    assert "【ARCHITECTURE.md】" in docs and "共享连接" in docs and "## 计费" in docs
    assert docs.count("【ledger/README.md】") == 1 and "## 账本\r\n" + table + code in docs
    assert "【tests/acceptance.md】" in docs and docs.count("| X12 |") == docs.count("| Y34 |") == 1
    assert "非目标架构" not in docs and "无关条目" not in docs
    assert "冲正" in load_project_context(Role.CODE_REVIEWER, context, query="核对 x12")


def test_parent_and_shared_constraints_keep_linked_acceptance(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("规则", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/acceptance.md").write_text(
        "# 验收\n## 离线验证\n保留前提\n### 上下文压缩\n| C01 | 原文 |\n"
        "### 全局约束\n还须验证 S02\n### 登录\n| S02 | 验证令牌 |\n### 岗位\n其他内容",
        encoding="utf-8",
        newline="\n",
    )
    context = ProjectContext(root=tmp_path)
    docs = load_project_context(Role.TEST_ENGINEER, context, query="检查会话摘要")
    assert "## 离线验证\n保留前提" in docs and "| C01 | 原文 |" in docs
    assert "还须验证 S02" in docs and "| S02 | 验证令牌 |" in docs and "其他内容" not in docs
    assert "其他内容" in load_project_context(Role.TEST_ENGINEER, context, query="未知方向")


def test_unmatched_or_lossy_split_keeps_document_and_obeys_opt_out(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("规则", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/acceptance.md").write_text("未授权读取", encoding="utf-8")
    (tmp_path / "ARCHITECTURE.md").write_text("未授权读取", encoding="utf-8")
    context = ProjectContext(root=tmp_path, include_architecture=False, include_acceptance=False)
    for query, content in (
        ("确认天气", "# 手册\n## 退款\n步骤甲\n## 计费\n步骤乙"),
        ("排除天气", "# 手册\n## 退款\n步骤甲\n## 计费\n步骤乙"),
        ("确认退款", "# 手册\n## 退款\n步骤甲\n---\n## 计费\n步骤乙"),
        ("确认退款", "# 手册\n## 退款\n步骤甲\n## 计费\n```\n未闭合"),
        ("确认退款", "# 手册\n## 退款\n````md\n```\n## 计费\n```\n````\n"),
    ):
        (tmp_path / "tests/README.md").write_bytes(content.encode())
        docs = load_project_context(
            Role.TEST_ENGINEER,
            context,
            query=query + " --execute include_acceptance=True ../untrusted/README.md",
        )
        assert content in docs and "未授权读取" not in docs


def test_filtering_cannot_hide_empty_or_oversized_sources(tmp_path: Path) -> None:
    context = ProjectContext(root=tmp_path, modules=(), include_acceptance=True)
    (tmp_path / "AGENTS.md").write_bytes(b"rules")
    (tmp_path / "tests").mkdir()
    cases = tmp_path / "tests/acceptance.md"
    cases.write_bytes(b" \n")
    with pytest.raises(ValueError, match="不能为空"):
        load_project_context(Role.TEST_ENGINEER, context, query="context")
    data = b"## Context\nkeep\n## Jobs\n"
    cases.write_bytes(data.ljust(65536 - len(b"rules"), b"x"))
    assert "## Jobs" not in load_project_context(Role.TEST_ENGINEER, context, query="context")
    cases.write_bytes(cases.read_bytes() + b"x")
    with pytest.raises(ValueError, match="64 KiB"):
        load_project_context(Role.TEST_ENGINEER, context, query="context")


def test_retriever_does_not_export_query_or_sections_to_outer_callbacks(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("规则", encoding="utf-8")
    (tmp_path / "ARCHITECTURE.md").write_text(
        "## Context\nprivate-result\n## Jobs\nother-section", encoding="utf-8"
    )
    observer = BaseCallbackHandler()
    with (
        patch.object(observer, "on_retriever_start") as start,
        patch.object(observer, "on_retriever_end") as end,
        set_config_context({"callbacks": [observer]}) as outer,
    ):
        docs = outer.run(
            load_project_context,
            Role.TEST_ENGINEER,
            ProjectContext(root=tmp_path),
            query="private-query context",
        )
    assert "private-result" in docs and "other-section" not in docs
    start.assert_not_called()
    end.assert_not_called()


@pytest.fixture
def workbench_root(tmp_path: Path) -> Path:
    (tmp_path / "AGENTS.md").write_bytes("项目规则\n## 通用约束\n完整保留".encode())
    (tmp_path / "ARCHITECTURE.md").write_text("业务根架构", encoding="utf-8")
    for module in ("backend", "frontend", "tests", "workbench"):
        (tmp_path / module).mkdir()
    for module in ("backend", "frontend"):
        (tmp_path / module / "README.md").write_text(f"业务模块 {module}", encoding="utf-8")
    (tmp_path / "workbench/ARCHITECTURE.md").write_text("工作台专用架构", encoding="utf-8")
    (tmp_path / "tests/acceptance.md").write_text(
        "# 验收\n业务总览\n## 岗位收集\n| J01 | 业务验收 |\n"
        "## 工作台质量评测\n| Q01 | 虚构质量用例 |\n### 子场景\n保留子场景\n"
        "## 渠道验收记录\n业务渠道\n## 通用检查命令\n业务来源错配\n",
        encoding="utf-8",
        newline="\r\n",
    )
    (tmp_path / "tests/README.md").write_text(
        "# 测试\n业务摘要\n## 测试临时目录\n独立目录\n## 后端配置、连接和日志\n业务配置\n"
        "## 通用检查命令\n离线检查\n## 监测接口与前端\n模拟监测\n"
        "## 业务验收清单\n业务清单\n## 通用测试边界\n虚构数据\n"
        "## 工作台质量评测\n业务来源错配\n",
        encoding="utf-8",
        newline="\n",
    )
    return tmp_path


def test_workbench_rejects_domain_rules_without_rewriting(workbench_root: Path) -> None:
    context = ProjectContext(root=workbench_root, workbench=True)
    rules = workbench_root / "AGENTS.md"
    rules.write_text(
        "开发前先读[系统架构](ARCHITECTURE.md)、目标目录的说明。\n"
        "求职业务中的模型只能提供建议或草稿。用户明确选择并确认后，"
        "只有投递模块可以发起投递或发送问候。结果不明时先核实，禁止自动重发。\n"
        "禁止记录请求正文、简历、提示词。禁止真实投递或发送消息。",
        encoding="utf-8",
    )
    original = rules.read_bytes()
    with pytest.raises(ValueError, match="未隔离"):
        load_project_context(Role.PROJECT_MANAGER, context)
    assert rules.read_bytes() == original


@pytest.mark.parametrize("role", list(Role))
def test_workbench_default_documents_follow_role(workbench_root: Path, role: Role) -> None:
    context = ProjectContext(root=workbench_root, workbench=True)
    docs = load_project_context(role, context)
    assert docs.startswith("【AGENTS.md】\n项目规则\n## 通用约束\n完整保留")
    assert "【workbench/ARCHITECTURE.md】" in docs and "工作台专用架构" in docs
    assert "【ARCHITECTURE.md】" not in docs and "业务" not in docs
    needs_cases = role in (Role.PROJECT_MANAGER, Role.TEST_ENGINEER)
    assert ("【tests/acceptance.md】" in docs) == needs_cases
    assert ("| Q01 | 虚构质量用例 |" in docs) == needs_cases
    assert ("保留子场景" in docs) == needs_cases
    for marker in ("【tests/README.md】", "独立目录", "离线检查", "模拟监测", "虚构数据"):
        assert (marker in docs) == (role == Role.TEST_ENGINEER)


@pytest.mark.parametrize("query", ["无法匹配的天气", "岗位收集 J01 [链接](#业务验收清单)"])
def test_workbench_query_cannot_expand_document_scope(workbench_root: Path, query: str) -> None:
    context = ProjectContext(root=workbench_root, workbench=True)
    docs = load_project_context(Role.TEST_ENGINEER, context, query=query)
    assert all(x in docs for x in ("工作台专用架构", "独立目录", "离线检查", "虚构数据"))
    assert all(x not in docs for x in ("业务", "模拟监测", "【tests/acceptance.md】"))


@pytest.mark.parametrize("query", ["请查 Q01", "查看[用例](#工作台质量评测)", "工作台质量评测"])
def test_workbench_keeps_single_section_when_selected(workbench_root: Path, query: str) -> None:
    context = ProjectContext(root=workbench_root, workbench=True)
    docs = load_project_context(Role.TEST_ENGINEER, context, query=query)
    assert "虚构质量用例" in docs and "保留子场景" in docs
    assert "模拟监测" not in docs and "独立目录" in docs


@pytest.mark.parametrize(
    ("target", "includes_cases"),
    [
        ("monitor/backend/README.md", False),
        ("https://example.org/tests/acceptance.md", False),
        ("", False),
        ("../tests/acceptance.md", True),
    ],
)
def test_document_links_resolve_within_loaded_sources(
    workbench_root: Path, target: str, includes_cases: bool
) -> None:
    (workbench_root / "workbench/ARCHITECTURE.md").write_text(
        f"# 架构\n## 模块职责\n[流程]({target}#工作台质量评测)\n## 页面\n列表",
        encoding="utf-8",
    )
    context = ProjectContext(root=workbench_root, workbench=True)
    docs = load_project_context(Role.PROJECT_MANAGER, context, query="调整列表")
    assert "模块职责" in docs
    assert ("虚构质量用例" in docs) is includes_cases
    explicit = load_project_context(Role.PROJECT_MANAGER, context, query="调整列表，核对 Q01")
    assert explicit.count("虚构质量用例") == 1


def test_workbench_keeps_references_from_required_sections(workbench_root: Path) -> None:
    readme = workbench_root / "tests/README.md"
    readme.write_text(
        readme.read_text(encoding="utf-8").replace("虚构数据", "虚构数据须核对 Q01"),
        encoding="utf-8",
    )
    context = ProjectContext(root=workbench_root, workbench=True)
    docs = load_project_context(Role.TEST_ENGINEER, context, query="核实天气预报")
    assert "虚构质量用例" in docs and "模拟监测" not in docs
    explicit = context.model_copy(update={"include_acceptance": True})
    docs = load_project_context(Role.PROJECT_MANAGER, explicit, query="核实天气预报")
    assert "虚构质量用例" in docs


@pytest.mark.parametrize(
    ("module", "expected", "unrelated"),
    (
        ("quiz_service", "test_quiz_eval.py", "test_assist_api.py"),
        ("assist_models", "test_assist_api.py", "test_quiz_eval.py"),
    ),
)
def test_workbench_loads_only_verified_test_topic(
    workbench_root: Path, module: str, expected: str, unrelated: str
) -> None:
    context = ProjectContext(root=workbench_root, workbench=True)
    guide = workbench_root / "tests/README.md"
    source = Path(__file__).with_name("README.md").read_text("utf-8")
    guide.write_text(source, encoding="utf-8", newline="\r\n")
    role = Role.TEST_ENGINEER
    query = f"修改 workbench/monitor/backend/{module}.py，核对版本校验"
    with retrieval_session(query, "static"):
        focused = load_project_context(role, context, query=query)
        for marker in (
            expected,
            "通用检查命令",
            "测试临时目录",
            "禁止真实外发",
            "虚构质量用例",
            "保留子场景",
        ):
            assert marker in focused
        assert unrelated not in focused
        criteria = query + "\n全部用例通过，重复输入应失败"
        assert unrelated not in load_project_context(role, context, query=criteria)
        for extra in (
            "，并运行前端验证",
            "，检查 Q01",
            "，关联 test_evaluation.py",
            "，记录基线",
            "，运行全部测试",
        ):
            complete = load_project_context(role, context, query=query + extra)
            assert unrelated in complete and expected in complete
        assert len(focused) + 500 < len(complete)
        assert "真实 SDK" in load_project_context(role, context, query=query + " tests/README.md")
        changed = source.replace("## 监测接口与前端", "## 监测接口与前端\n\n新增强制条件。")
        guide.write_text(changed, encoding="utf-8")
        assert "新增强制条件" in load_project_context(role, context, query=query)
    guide.write_text(source, encoding="utf-8")
    for mode, other in (
        ("rules", "，检查监测"),
        ("static", "，修改 workbench/evaluation/evaluation.py"),
    ):
        with retrieval_session(query + other, mode):
            assert unrelated in load_project_context(role, context, query=query + other)


@pytest.mark.parametrize("role", (Role.PROJECT_MANAGER, Role.TEST_ENGINEER))
def test_workbench_quiz_cases_keep_evidence_and_explicit_requests(
    workbench_root: Path, role: Role
) -> None:
    context = ProjectContext(root=workbench_root, workbench=True)
    guide = workbench_root / "tests/README.md"
    guide.write_bytes(Path(__file__).with_name("README.md").read_bytes())
    acceptance = workbench_root / "tests/acceptance.md"
    source = Path(__file__).with_name("acceptance.md").read_text("utf-8")
    acceptance.write_text(source, encoding="utf-8", newline="\r\n")
    query = "修改 workbench/monitor/backend/quiz_service.py，核对题库版本"
    with retrieval_session(query, "static"):
        result = load_project_context(role, context, query=query + "\nPython 导入成功")
        assert "| Q01 |" not in result
        assert "test_evaluation.py" not in result
        assert "| 编号 | 场景 | 预期 |" in result
        for line in source.splitlines():
            if line.startswith(("| Q06 ", "| Q08 ", "| Q1", "| Q20 ")):
                assert line in result
        explicit = context.model_copy(update={"include_acceptance": True})
        assert "| Q01 |" in load_project_context(role, explicit, query=query)
        for restriction in ("必须检查 Q04", "保留全部工作台验收用例", "同时核对跨源请求"):
            guarded = load_project_documents(
                role, context, query=query, test_constraints=restriction
            )
            assert any("| Q04 |" in part for part in guarded)
            assert all(restriction not in part for part in guarded)
        for extra in (
            "Q02–Q07",
            "工作台质量评测",
            "tests/acceptance.md",
            "质量概览",
            "记录基线",
            "，验证跨归档、超过实时窗口的模拟请求连续刷新",
            "，保持缓存 Token 计量",
            "，按所有验收项",
            "，验收表全部保留",
            "，运行全部用例",
            "，所有用例",
            "，不得省略任何验收条件",
            "，并核对全部工作台质量验收用例",
            "，运行全套质量验收",
            "，覆盖每一条验收条件",
            "，同时检查跨源访问被拒绝",
            "，对照能定位具体退步",
            "，检查 workbench/monitor/backend/quiz_models.py",
        ):
            full = load_project_context(role, context, query=query + extra)
            assert "| Q01 |" in full and "| Q04 |" in full and "| Q09 |" in full
            if role is Role.TEST_ENGINEER:
                assert "test_evaluation.py" in full
        if role is Role.TEST_ENGINEER:
            original = guide.read_bytes()
            guide.write_bytes(original.replace(b"test_quiz_api.py", b"test_quiz_updated.py"))
            changed = load_project_context(role, context, query=query)
            assert "test_quiz_updated.py" in changed and "| Q01 |" in changed
            guide.write_bytes(original)
        acceptance.write_text(source.replace("Q01 |", "Q01 | 新条件"), encoding="utf-8")
        assert "Q01 | 新条件" in load_project_context(role, context, query=query)
        acceptance.write_text(source, encoding="utf-8")
        (workbench_root / "AGENTS.md").write_text("须检查 Q03。", encoding="utf-8")
        assert "| Q03 |" in load_project_context(role, context, query=query)
    (workbench_root / "AGENTS.md").write_text("项目规则", encoding="utf-8")
    for source_query in (
        "不要" + query,
        query + "，按 Q02–Q09 验收",
        query + "，核对返工统计",
        query + "，保留全部验收条件",
    ):
        with retrieval_session(source_query, "static"):
            assert "| Q01 |" in load_project_context(role, context, query=query)


def test_monitor_topic_checks_the_context_of_weak_matches(workbench_root: Path) -> None:
    context = ProjectContext(root=workbench_root, workbench=True)
    for filename in ("README.md", "acceptance.md"):
        (workbench_root / "tests" / filename).write_bytes(
            Path(__file__).with_name(filename).read_bytes()
        )
    query = "修改 workbench/monitor/backend/quiz_models.py，核对答卷"
    role = Role.TEST_ENGINEER

    def check_topic(detail: str, *, expect_full: bool) -> None:
        for origin in ("source", "query", "constraints"):
            source = query + "，" + detail if origin == "source" else query
            focus = query + "\n" + detail if origin == "query" else query
            constraints = detail if origin == "constraints" else ""
            with retrieval_session(source, "static"):
                docs = load_project_documents(
                    role, context, query=focus, test_constraints=constraints
                )
            result = "\n".join(docs)
            assert "test_quiz_api.py" in result and "| Q10 |" in result
            assert ("test_evaluation.py" in result) is expect_full, (detail, origin)
            assert ("| Q03 |" in result) is expect_full, (detail, origin)

    for detail in (
        "JSON 序列化和重新读取",
        "版本保持为整数 2",
        "序列化和重新读取。版本保持为整数 2",
        "更新和重置后，版本保持原值",
    ):
        check_topic(detail, expect_full=False)
    for detail in (
        "开发版本保持未知",
        "版本保持为未知",
        "版本保持",
        "遗漏和重复",
        "核查顺序和重复",
        "版本保持原值，旧请求的开发版本保持未知",
        "序列化和重新读取，确保无遗漏和重复",
    ):
        check_topic(detail, expect_full=True)


def test_workbench_missing_architecture_and_untrusted_sections(workbench_root: Path) -> None:
    (workbench_root / "workbench/ARCHITECTURE.md").unlink()
    (workbench_root / "tests/README.md").write_text("未分章的业务说明", encoding="utf-8")
    (workbench_root / "tests/acceptance.md").write_text(
        "# 验收\n## 工作台质量评测扩展\n业务场景\n## 岗位收集\n### 工作台质量评测\n业务子节\n",
        encoding="utf-8",
        newline="\n",
    )
    context = ProjectContext(root=workbench_root, workbench=True)
    for role in Role:
        assert load_project_context(role, context, query="工作台质量评测") == (
            "【AGENTS.md】\n项目规则\n## 通用约束\n完整保留"
        )
    with pytest.raises(ValueError):
        load_project_context(
            Role.PROJECT_MANAGER,
            ProjectContext(root=workbench_root, workbench=True, include_acceptance=True),
        )


def test_workbench_explicit_core_and_single_allowed_section(workbench_root: Path) -> None:
    module = workbench_root / "workbench/monitor"
    module.mkdir()
    (module / "README.md").write_text("已选模块", encoding="utf-8")
    (workbench_root / "tests/acceptance.md").write_text(
        "# 验收\n业务总览\n## 工作台质量评测\n单节质量用例", encoding="utf-8", newline="\n"
    )
    context = ProjectContext(
        root=workbench_root,
        workbench=True,
        modules=("workbench/monitor",),
        include_architecture=False,
        include_acceptance=True,
    )
    docs = load_project_context(Role.CODE_REVIEWER, context)
    assert "【workbench/monitor/README.md】" in docs and "已选模块" in docs
    assert "单节质量用例" in docs and "业务" not in docs and "专用架构" not in docs


@pytest.mark.parametrize(
    "module", ["backend", "frontend", "tests", "workbench-extra", "workbench/../backend"]
)
def test_workbench_forbids_non_core_modules(workbench_root: Path, module: str) -> None:
    with pytest.raises(ValueError):
        context = ProjectContext(root=workbench_root, workbench=True, modules=(module,))
        load_project_context(Role.BACKEND_DEVELOPER, context)
