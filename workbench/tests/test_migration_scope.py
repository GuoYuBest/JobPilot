"""工具与自动检索拒绝旧目录和未授权的工作台源码。"""

import subprocess
from pathlib import Path

import pytest

from workbench.tools.retrieval_scope import load_sources
from workbench.tools.tool_scope import (
    ToolError,
    list_sources,
    read_text,
    resolve_paths,
    source_scope,
)


def test_workbench_sources_exclude_previous_layout(tmp_path: Path) -> None:
    allowed = {
        "workbench/agents/role_prompts.py",
        "workbench/context/context_store.py",
        "workbench/evaluation/evaluation.py",
        "workbench/evaluation/evaluation_store.py",
        "workbench/evaluation/question_bank.py",
        "workbench/evaluation/quiz_models.py",
        "workbench/evaluation/quiz_store.py",
        "workbench/monitor/backend/quiz_api.py",
        "workbench/monitor/frontend/src/App.tsx",
        "workbench/workflow/task_store.py",
    }
    denied = {
        "core/monitor/backend/quiz_models.py",
        "core/monitor/frontend/src/Legacy.tsx",
        "core/roles/role_prompts.py",
        "core/monitor/backend/p1-questions.json",
        "core/monitor/code-workflow.json",
        "core/monitor/swe_checks.py",
        "core/monitor/swe_dataset.py",
        "core/monitor/swe_eval.py",
        "tests/test_swe_hidden.py",
        "workbench/evaluation/swe_checks.py.txt",
        "workbench/evaluation/quiz_models.py.bak.py",
        "workbench/evaluation/swe_eval.py",
        "workbench/evaluation/swe_dataset.py",
        "workbench/evaluation/code_cases.py",
        "workbench/evaluation/retrieval-cases.json",
        "workbench/monitor/backend/p0-questions.json",
        "workbench/unknown/source.py",
        "workbench/config/settings.json",
        "workbench/tests/test_private.py",
    }
    for path in allowed | denied:
        source = tmp_path / path
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("# example", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    with source_scope():
        assert set(list_sources(tmp_path)) == allowed
        assert set(resolve_paths(tmp_path, "**/*")) == allowed
        assert set(load_sources(tmp_path)) == allowed
        assert set(load_sources(tmp_path, include_frontend=False)) == {
            p for p in allowed if p.endswith(".py")
        }
        for name in denied | {"workbench/EVALUATION/swe_dataset.py"}:
            with pytest.raises(ToolError, match="invalid_path"):
                read_text(tmp_path, name)
