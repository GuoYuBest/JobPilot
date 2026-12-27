"""旧复盘兼容回执不再读取任务或申请工作台模型。"""

from pathlib import Path
from unittest.mock import patch

import pytest

from workbench.workflow.retrospective import run_retrospective


def test_retired_retrospective_does_not_read_task_or_call_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "tasks.db"
    monkeypatch.setattr("workbench.workflow.task_store._get_task_path", lambda: store)
    with patch("workbench.models.codex_model.CodexChatModel._generate") as model:
        result = run_retrospective("a" * 32, expected_revision=1)

    assert result.status == "unavailable"
    assert result.evidence is None and result.advice is None
    assert result.request_id is None and "退役" in result.message
    model.assert_not_called()
    assert not store.exists()
