"""工具清单和点名源码定位共享的目录约定，不授予文件访问权限。"""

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
# 仅允许监测台使用的评测源码，不包括题库、判题脚本或基准答案。
EVALUATION_SOURCES = frozenset(
    {
        "evaluation.py",
        "evaluation_store.py",
        "question_bank.py",
        "quiz_models.py",
        "quiz_store.py",
    }
)
