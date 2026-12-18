"""工具清单和点名源码定位共享的目录约定，不授予文件访问权限。"""

from pathlib import Path

WORKBENCH_MODULES = frozenset(
    {
        "agents",
        "context",
        "logger",
        "models",
        "monitor",
        "retrieval",
        "tools",
        "workflow",
    }
)
# 仅允许原监测后端的业务源码，不包括题库、判题脚本或基准答案。
EVALUATION_SOURCES = frozenset(
    {
        "evaluation.py",
        "evaluation_store.py",
        "question_bank.py",
        "quiz_models.py",
        "quiz_store.py",
    }
)
LEGACY_MODULES = (
    "core/monitor/backend",
    "core/monitor",
    "core/roles",
    "core/intent",
    "core/development",
    "core/logger",
)


def workbench_directory(root: Path) -> Path:
    """旧 SWE 快照只有 core。优先使用当前工作台，缺少架构时不跨目录回退。"""
    if not (root / "workbench").exists() and (root / "core").is_dir():
        return Path("core")
    return Path("workbench")
