"""按本次调用的项目和模块读取开发规则。"""

from pathlib import Path

from langchain_core.documents import Document
from langsmith import tracing_context
from pydantic import BaseModel, ConfigDict, field_validator

from .project_ranking import is_workbench_only
from .role_prompts import Role
from .section_retriever import ProjectSectionRetriever
from .workbench_docs import scope_document

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_MODULES = {
    Role.BACKEND_DEVELOPER: ("backend",),
    Role.FRONTEND_DEVELOPER: ("frontend",),
    Role.TEST_ENGINEER: ("tests",),
}
_MAX_DOCUMENT_BYTES = 64 * 1024


class ProjectContext(BaseModel):
    """由可信调用方指定项目根目录和相对模块目录，不能从用户消息推断路径。"""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    root: Path = _PROJECT_ROOT
    modules: tuple[str, ...] | None = None
    workbench: bool = False
    include_architecture: bool = True
    include_acceptance: bool | None = None

    @field_validator("root")
    @classmethod
    def validate_root(cls, root: Path) -> Path:
        if not root.is_absolute():
            raise ValueError("项目根目录必须是绝对路径")
        return root


def _select_documents(role: Role, context: ProjectContext) -> dict[Path, bool]:
    """返回相对路径和是否必需。显式选择的文档不能默默缺失。"""
    documents = {Path("AGENTS.md"): True}
    if context.include_architecture:
        documents[Path("core/ARCHITECTURE.md" if context.workbench else "ARCHITECTURE.md")] = False
    modules = context.modules
    if modules is None:
        modules = _DEFAULT_MODULES.get(role, ())
        if context.workbench:
            modules = ()
            if role is Role.TEST_ENGINEER:
                documents[Path("tests/README.md")] = False
        if role in (Role.BACKEND_DEVELOPER, Role.FRONTEND_DEVELOPER) and is_workbench_only():
            modules = ()
    for module in modules:
        directory = Path(module)
        if (
            (context.workbench and directory.parts[:1] != ("core",))
            or directory.anchor
            or not directory.parts
            or any(part.startswith(".") or ":" in part or "\\" in part for part in directory.parts)
        ):
            raise ValueError("模块必须是项目内的相对目录")
        documents[directory / "README.md"] = context.modules is not None
    if context.include_acceptance or (
        context.include_acceptance is None and role in (Role.PROJECT_MANAGER, Role.TEST_ENGINEER)
    ):
        documents[Path("tests/acceptance.md")] = context.include_acceptance is True
    return documents


def load_project_context(role: Role, context: ProjectContext, *, query: str = "") -> str:
    """按来源顺序拼接选定资料，空查询保留全文。"""
    return "\n\n".join(load_project_documents(role, context, query=query))


def load_project_documents(
    role: Role, context: ProjectContext, *, query: str = ""
) -> tuple[str, ...]:
    """按文件保留边界。首项固定为完整根规则，其余文件核验并限量读取后按任务筛选章节。"""
    root = context.root.resolve(strict=True)
    documents: list[Document] = []
    remaining = _MAX_DOCUMENT_BYTES
    for relative, is_required in _select_documents(role, context).items():
        path = root / relative
        if path.resolve() != path:
            raise ValueError("项目文档不能通过链接重定向")
        if not is_required and not path.exists():
            continue
        if not path.is_file():
            raise FileNotFoundError(f"缺少项目文档 {relative.as_posix()}")
        with path.open("rb") as source:
            data = source.read(remaining + 1)
        if len(data) > remaining:
            raise ValueError("项目文档总量超过 64 KiB，请缩小模块范围或精简文档")
        remaining -= len(data)
        text = data.decode("utf-8-sig")
        if context.workbench:
            text = scope_document(relative.as_posix(), text)
        if not text.strip():
            if is_required:
                raise ValueError(f"项目文档 {relative.as_posix()} 不能为空")
            continue
        documents.append(Document(page_content=text, metadata={"source": relative.as_posix()}))

    # 规则不进入检索器。查询和检索结果不能转交外层回调或远程追踪。
    rules, *references = documents
    if query.strip() and references:
        with tracing_context(enabled=False):
            references = ProjectSectionRetriever(documents=references).invoke(
                query, config={"callbacks": []}
            )
    return tuple(
        f"【{doc.metadata['source']}】\n{doc.page_content}" for doc in (rules, *references)
    )
