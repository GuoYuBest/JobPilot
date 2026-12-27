"""模拟可信入口的单次开发、暂停取消和非开发来源隔离。"""

from pathlib import Path
from unittest.mock import Mock

import pytest
import test_development

from backend import config
from backend.config.settings import GemmaStages
from workbench.capture import sample_store
from workbench.capture.session import development_cli
from workbench.workflow.entry import ChatRequest, run_development

cli_fixture = test_development.cli


@pytest.fixture
def samples(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cli_fixture: Mock) -> Path:
    path = tmp_path / "samples.db"
    settings = config.get_development_settings()
    assert settings.capture.enabled and settings.capture.stages == GemmaStages.all_enabled()
    monkeypatch.setattr(sample_store, "_get_sample_path", lambda: path)
    monkeypatch.setattr("workbench.capture.session._revision", lambda: None)
    return path


def test_retired_workbench_cannot_create_a_capture(
    samples: Path, cli_fixture: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "workbench.capture.session.capture_request", Mock(side_effect=AssertionError)
    )
    with development_cli():
        result = run_development(ChatRequest(text="已退役任务"), execute=True)

    assert result.status == "unavailable" and result.request_id is None
    assert not samples.exists()
    cli_fixture.assert_not_called()
