"""按响应归类、重复通知、缺失数据及脱敏。"""

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from core.development.swe_usage import TurnMeter, measure_trial, start_meter
from core.monitor.backend.swe_api import Outcome
from core.monitor.swe_trial import TrialReceipt, _record_stages


def _report(meter: TurnMeter, inputs: int, cached: int, outputs: int) -> None:
    total = {"inputTokens": inputs, "cachedInputTokens": cached, "outputTokens": outputs}
    meter.observe("thread/tokenUsage/updated", {"tokenUsage": {"total": total}})


def _receipt() -> TrialReceipt:
    return TrialReceipt(
        status="blocked",
        reason="测试",
        elapsed_ms=3000,
        input_tokens=30,
        output_tokens=4,
        fixed=None,
        retained=None,
        request_id=None,
    )


def test_cumulative_usage_isolated_and_redacted(tmp_path: Path) -> None:
    with measure_trial() as meters:
        first = start_meter()
        event = {"item": {"type": "commandExecution", "id": "1", "command": "rg private-test"}}
        first.observe("item/started", event)
        _report(first, 0, 0, 0)
        _report(first, 10, 5, 1)
        first.observe("item/completed", event)
        first.observe("item/started", {"item": {"type": "fileChange", "id": "2"}})
        _report(first, 10, 5, 1)
        _report(first, 20, 12, 2)
        second = start_meter()
        _report(second, 10, 1, 2)
        result = _receipt()
        _record_stages(result, meters, tmp_path)
    with pytest.raises(RuntimeError):
        start_meter()
    assert result.stages
    assert [(s.stage, s.input_tokens, s.cached_input_tokens) for s in result.stages] == [
        ("search", 10, 5),
        ("edit", 10, 7),
        ("final", 10, 1),
    ]
    data = (tmp_path / "usage.json").read_text(encoding="utf8")
    assert "private-test" not in data and len(json.loads(data)) == 2
    assert TrialReceipt.model_validate_json(result.model_dump_json()) == result


@pytest.mark.parametrize(
    ("cmd", "stage"),
    [
        ("Get-Content file", "read"),
        ("npm test", "verify"),
        ("tsc --noEmit", "verify"),
        ("python -m ruff format x", "edit"),
        ("uv run python -m ruff format x", "edit"),
        ("python -m ruff format --check x", "verify"),
        ("uv run --locked --no-cache python -m pytest tests", "verify"),
        ("Get-Content file; rg x", "mixed"),
        ("custom-tool secret", "other"),
    ],
)
def test_actions(cmd: str, stage: str) -> None:
    meter = TurnMeter()
    meter.observe("item/completed", {"item": {"type": "commandExecution", "command": cmd}})
    _report(meter, 12, 2, 5)
    assert meter.samples[0].stage == stage


def test_invalid_and_partial_counts_are_not_estimated(tmp_path: Path) -> None:
    meter = TurnMeter()
    _report(meter, 20, 12, 3)
    result = _receipt()
    _record_stages(result, [meter], tmp_path)
    assert result.stages is None
    _report(meter, 10, 9, 2)
    _report(meter, 30, 15, 4)
    assert not meter.is_complete
    meter = TurnMeter()
    _report(meter, 30, 31, 4)
    assert not meter.is_complete
    meter = TurnMeter()
    meter.observe("thread/tokenUsage/updated", {})
    assert not meter.is_complete


@pytest.mark.parametrize(
    "change",
    [
        {"input_tokens": 31},
        {"output_tokens": 3},
        {"cached_input_tokens": 31},
        {"elapsed_ms": 3001},
        {"responses": 0},
        {"stage": "private-test"},
        {"responses": True},
    ],
)
def test_stage_contract(change: dict[str, Any]) -> None:
    raw = _receipt().model_dump(exclude={"patch_sha256"})
    stage = dict(
        stage="final",
        input_tokens=30,
        cached_input_tokens=8,
        output_tokens=4,
        elapsed_ms=100,
        responses=1,
    )
    assert Outcome.model_validate(raw | {"stages": [stage]}).stages
    for invalid in ([], [stage | change], [stage, stage]):
        with pytest.raises(ValidationError):
            Outcome.model_validate(raw | {"stages": invalid})
