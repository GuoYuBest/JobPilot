from pathlib import Path
from unittest.mock import patch

import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from core.roles import ProjectContext, Role, get_agent
from core.roles.project_context import load_project_context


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
    monkeypatch.setattr("core.roles.role_agents._agents", {})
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
