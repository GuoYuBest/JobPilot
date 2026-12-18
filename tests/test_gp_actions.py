"""用隔离的开发日志验证 GP 工具配对、缺测和固定分类。"""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from workbench.evaluation import gp_actions
from workbench.evaluation.gp_actions import read_gp_actions
from workbench.logger.llm_log import LLM_LOG_FILE

_ID = "a" * 32


@pytest.fixture
def log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(gp_actions, "get_llm_log_directory", lambda _: tmp_path)
    return tmp_path / LLM_LOG_FILE


def _line(event: str, name: str = "run_tests", **fields: object) -> str:
    row: dict[str, object] = dict(
        event=event,
        request_id=_ID,
        timestamp="2026-01-01T00:00:00Z",
        level="INFO",
        message="不应进入统计",
        arguments=["模拟参数"],
        output="模拟输出",
    )
    if event.startswith("tool."):
        row["role"] = "backend_developer"
        if name == "file_change":
            row["tool"] = name
        else:
            row.update(tool="dynamic_tool_call", tool_name=name)
        if event != "tool.started":
            row["elapsed_ms"] = 1.25
    row.update(fields)
    return json.dumps(row) + "\n"


_BEGIN = _line("request.started")
_END = _line("request.finished")
_CALL = _line("tool.started")
_DONE = _line("tool.completed")


def test_gp_actions_across_logs_preserve_counts_and_discard_text(log: Path) -> None:
    archive = log.with_name(log.name + ".2026-01-01")
    archive.write_text("bad\n" + _BEGIN + _CALL, encoding="utf8")
    extra = ["inspect_code", "read_batch", "file_change", "git_diff"]
    log.write_text(
        _line("tool.unconfirmed", request_id="b" * 32)
        + _line("tool.failed", elapsed_ms=2)
        + _CALL
        + _DONE
        + "".join(_line("tool.started", name) + _line("tool.completed", name) for name in extra)
        + _END
        + "bad\n",
        encoding="utf8",
    )
    assert read_gp_actions(_ID, 6) == [
        dict(name="run_tests", calls=2, failed=1, elapsed_ms=3.25),
        *(dict(name=name, calls=1, failed=0, elapsed_ms=1.25) for name in extra),
    ]
    assert read_gp_actions(_ID, 5) is None
    assert read_gp_actions(_ID, 7) is None


@pytest.mark.parametrize(
    "events",
    [
        _CALL,
        _DONE,
        _CALL + _CALL + _DONE,
        _CALL + _DONE + _DONE,
        _CALL + _line("tool.unconfirmed"),
        _CALL + _line("tool.completed", "read_batch"),
        _CALL + _line("tool.completed", role="test_engineer"),
        _CALL + _line("tool.completed", item_id="a"),
        _CALL + _line("tool.completed", elapsed_ms=None),
        _CALL + _line("tool.completed", elapsed_ms=-1),
        _CALL + _line("tool.completed", exit_code=1),
        _CALL + _line("tool.completed", request_id="b" * 32),
        _line("tool.started", "search_code") + _line("tool.completed", "search_code"),
        _CALL + "bad\n" + _DONE,
        _BEGIN + _CALL + _DONE,
        _CALL + _DONE + _END,
    ],
)
def test_unconfirmed_evidence_is_not_aggregated(log: Path, events: str) -> None:
    log.write_text(_BEGIN + events + _END, encoding="utf8")
    assert read_gp_actions(_ID, 1) is None


def test_zero_requires_request_boundaries(log: Path) -> None:
    assert read_gp_actions(_ID, 0) is None
    for data in (_BEGIN, _END, _CALL + _BEGIN + _END, _BEGIN + _END + _CALL):
        log.write_text(data, encoding="utf8")
        assert read_gp_actions(_ID, 0) is None
    log.write_text(_BEGIN + _END, encoding="utf8")
    assert read_gp_actions(_ID, 0) == []
    assert read_gp_actions(_ID, False) is None
    assert read_gp_actions("b" * 32, 0) is None


def test_archive_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gp_actions, "iter_history", Mock(side_effect=OSError))
    assert read_gp_actions(_ID, 1) is None
