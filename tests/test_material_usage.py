"""仅用虚构签收事件校验 G 计量，不调用模型。"""

from datetime import UTC, datetime

import pytest

from workbench.agents import Role
from workbench.evaluation.material_usage import MaterialCounts, measure_materials
from workbench.evaluation.trial_metrics import trial_materials
from workbench.monitor.backend.monitor_events import MonitorEvent

_RID = "a" * 32
_BUILD = "c" * 16


def _event(event: str, **fields: object) -> MonitorEvent:
    return MonitorEvent.model_validate(
        dict(
            request_id=_RID,
            timestamp=datetime(2026, 1, 1, tzinfo=UTC),
            event=event,
            level="INFO",
            **fields,
        )
    )


def _delivery(event: str, **fields: object) -> MonitorEvent:
    data: dict[str, object] = dict(
        agent_call_id="b" * 32, role=Role.BACKEND_DEVELOPER, item_id="item_1"
    )
    data.update(fields)
    return _event("material." + event, **data)


_START = _event("request.started", build_id=_BUILD)
_END = _event("request.finished")
_READ = _delivery("read", before_tokens=20, after_tokens=8)
_AGAIN = _delivery("reread", after_tokens=20)


def test_distinct_receipts_and_all_costs() -> None:
    usage = trial_materials(
        [
            _START,
            _event("material.read", elapsed_ms=12, gemma_tokens=110),
            _READ,
            _AGAIN,
            _AGAIN,
            _delivery("read", item_id="item_2", before_tokens=20, after_tokens=20),
            _delivery("diff", agent_call_id="e" * 32, before_tokens=20, after_tokens=9),
            _delivery("diff_reread", agent_call_id="e" * 32, after_tokens=20),
            _event("material.test", before_tokens=55, after_tokens=22),
            _END,
        ],
        _RID,
        _BUILD,
    )
    assert usage
    assert usage.read.reread_rate == 0.5 and usage.diff.reread_rate == 1
    total = usage.total
    assert total.reread_rate == 2 / 3
    assert total.rereads == 3 and total.reread_tokens == 60
    assert total.net_tokens == 12 + 11 - 60


def test_unknown_rate_is_not_zero() -> None:
    empty = measure_materials([]).total
    assert empty.reread_rate is None and empty.net_tokens == 0
    current = measure_materials([_READ]).total
    assert current.reread_rate == 0
    original = _event("material.read", before_tokens=20, after_tokens=8)
    old = measure_materials(
        [original, original, _delivery("reread", item_id=None, after_tokens=20)]
    ).total
    assert old.reread_rate is None and old.rereads == 1 and old.net_tokens == 4
    combined = MaterialCounts.combine([current, empty, old])
    assert combined.reread_rate is None and combined.net_tokens == 16


@pytest.mark.parametrize(
    "rows",
    [
        [_READ, _READ],
        [_AGAIN, _READ],
        [_READ, _delivery("reread", after_tokens=21)],
        [_READ, _delivery("reread", item_id="item_2", after_tokens=20)],
        [_READ, _delivery("reread", item_id=None, after_tokens=20)],
        [_READ, _delivery("reread", role=Role.FRONTEND_DEVELOPER, after_tokens=20)],
        [_READ, _delivery("diff_reread", after_tokens=20)],
        [_event("material.diff", item_id="item_1", before_tokens=20, after_tokens=9)],
        [_delivery("read", before_tokens=20)],
        [_delivery("read", before_tokens=20, after_tokens=0)],
        [_delivery("read", before_tokens=20, after_tokens=8, elapsed_ms=10)],
        [_event("request.paused")],
        [_END, _START],
        [_READ.model_copy(update={"request_id": "d" * 32})],
    ],
)
def test_bad_receipts_never_score(rows: list[MonitorEvent]) -> None:
    assert trial_materials([_START, *rows, _END], _RID, _BUILD) is None


def test_missing_or_stale_build_and_invalid_counts() -> None:
    assert trial_materials([_START, _READ], _RID, _BUILD) is None
    assert trial_materials([_START, _READ, _END], _RID, "d" * 16) is None
    counts = measure_materials([_READ, _AGAIN]).read
    with pytest.raises(ValueError, match="精简签收"):
        MaterialCounts.model_validate(counts.model_dump() | {"reread_deliveries": 2})
