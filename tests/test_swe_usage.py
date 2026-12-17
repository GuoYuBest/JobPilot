"""按响应归类、重复通知、缺失数据及脱敏。"""

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from core.development.swe_usage import TurnMeter, measure_trial, start_meter
from core.logger.command_labels import parse_command
from core.monitor.backend.swe_api import REPORT_NAME, Outcome, SweReport, read_swe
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


_PARTS = {
    "root_chars": 1,
    "reference_chars": 2,
    "role_chars": 3,
    "instructions_chars": 4,
    "task_chars": 5,
    "envelope_chars": 6,
    "schema_chars": 80,
}


def test_context_counts_follow_calls_without_changing_usage(tmp_path: Path) -> None:
    prompt = "private-模拟\n甲乙".ljust(21)
    supplied = dict(reversed(_PARTS.items()))
    extra = dict(_PARTS, task_chars=6, schema_chars=0)
    with measure_trial() as meters:
        first = start_meter("intent", prompt, parts=supplied)
        supplied.clear()
        _report(first, 12, 5, 1)
        _report(first, 20, 12, 2)
        second = start_meter("project_manager", prompt + "续", parts=extra)
        _report(second, 10, 1, 2)
        result = _receipt()
        _record_stages(result, meters, tmp_path)
    counts = json.loads((tmp_path / "context.json").read_text(encoding="utf8"))
    usage = json.loads((tmp_path / "usage.json").read_text(encoding="utf8"))
    assert counts == [_PARTS, extra]
    assert result.cache_calls and len(result.cache_calls) == len(usage) == len(counts)
    for row, call, turn in zip(counts, result.cache_calls, usage, strict=True):
        assert sum(row.values()) - row["schema_chars"] == call.prompt_chars
        assert turn[0]["input_tokens"] == call.first_input_tokens
        assert len(turn) == call.responses
    assert "root_chars" not in result.model_dump_json() + json.dumps(usage)


@pytest.mark.parametrize(
    "parts",
    [
        None,
        {},
        {key: value for key, value in _PARTS.items() if key != "schema_chars"},
        dict(_PARTS, private_command=0),
        dict(_PARTS, root_chars=True),
        dict(_PARTS, root_chars=1.0),
        dict(_PARTS, role_chars=-1, task_chars=9),
        dict(_PARTS, reference_chars=3),
        dict(_PARTS, schema_chars="private"),
        dict(_PARTS, schema_chars=-1),
        dict(_PARTS, schema_chars=2**53),
    ],
)
def test_invalid_context_omits_whole_file_only(tmp_path: Path, parts: Any) -> None:
    with measure_trial() as meters:
        first = start_meter("intent", "甲" * 21, parts=_PARTS)
        second = start_meter("project_manager", "乙" * 21, parts=parts)
        assert second.parts is None
        _report(first, 20, 12, 2)
        _report(second, 10, 1, 2)
        result = _receipt()
        _record_stages(result, meters, tmp_path)
    assert result.cache_calls and len(result.cache_calls) == 2
    assert (tmp_path / "usage.json").exists()
    assert not (tmp_path / "context.json").exists()


def test_context_requires_prompt_and_confirmed_first_response(tmp_path: Path) -> None:
    with measure_trial():
        assert start_meter(parts=_PARTS).parts is None
        meter = start_meter("intent", "甲" * 21, parts=_PARTS)
        _observe_counts(meter, (30, 5, 4), (12, 5, 2))
        result = _receipt()
        _record_stages(result, [meter], tmp_path)
    assert result.stages and not result.cache_calls
    assert not (tmp_path / "context.json").exists()


def _observe_counts(
    meter: TurnMeter,
    total: tuple[int, int, int],
    last: tuple[int, int, int],
    writes: int | None = None,
) -> None:
    fields = ("inputTokens", "cachedInputTokens", "outputTokens")
    counts = dict(zip(fields, total, strict=True))
    if writes is not None:
        counts["cacheWriteInputTokens"] = writes
    usage = {"total": counts, "last": dict(zip(fields, last, strict=True))}
    meter.observe("thread/tokenUsage/updated", {"tokenUsage": usage})


def test_thread_usage_deltas_across_three_turns(tmp_path: Path) -> None:
    with measure_trial() as meters:
        first = start_meter("project_manager", "private-first")
        _observe_counts(first, (10, 5, 1), (10, 5, 1), 3)
        _observe_counts(first, (14, 7, 2), (4, 2, 1), 4)
        assert first.context_tokens == 5
        second = start_meter("project_manager", "private-second")
        second.resume_from(first)
        second.observe("item/started", {"item": {"type": "fileChange", "id": "f"}})
        _observe_counts(second, (14, 7, 2), (4, 2, 1), 4)
        assert not second.samples and second.context_tokens is None
        assert second.cache_write_input_tokens is None
        _observe_counts(second, (22, 8, 3), (8, 1, 1), 6)
        _observe_counts(second, (22, 8, 3), (8, 1, 1), 7)
        assert second.context_tokens == 9 and second.cache_write_input_tokens == 3
        assert len(second.samples) == 1 and second.samples[0].stage == "edit"
        third = start_meter("project_manager", "private-third")
        third.resume_from(second)
        _observe_counts(third, (30, 16, 4), (8, 8, 1), 7)
        assert third.context_tokens == 9 and third.cache_write_input_tokens == 0
        result = _receipt()
        _record_stages(result, meters, tmp_path)
    assert result.cache_calls
    assert [
        (c.input_tokens, c.cached_input_tokens, c.cache_write_input_tokens)
        for c in result.cache_calls
    ] == [(14, 7, 4), (8, 1, 3), (8, 8, 0)]
    assert result.cache_calls[1].first_input_tokens == 8
    assert result.cache_calls[2].first_cached_input_tokens == 8
    assert "private-" not in (tmp_path / "usage.json").read_text()
    assert TrialReceipt.model_validate_json(result.model_dump_json()) == result


def test_missing_write_boundary_only_affects_adjacent_turns() -> None:
    first, second, third = TurnMeter(), TurnMeter(), TurnMeter()
    _observe_counts(first, (10, 3, 1), (10, 3, 1), 2)
    _observe_counts(first, (14, 5, 3), (4, 2, 2))
    assert first.context_tokens == 6 and first.cache_write_input_tokens is None
    second.resume_from(first)
    _observe_counts(second, (20, 7, 4), (6, 2, 1), 6)
    assert second.cache_write_input_tokens is None
    third.resume_from(second)
    _observe_counts(third, (25, 10, 5), (5, 3, 1), 7)
    assert third.cache_write_input_tokens == 1


def test_resume_requires_complete_budget_and_unused_meter() -> None:
    first = TurnMeter("project_manager")
    second = TurnMeter("project_manager")
    with pytest.raises(ValueError):
        second.resume_from(first)
    _report(first, 10, 0, 1)
    assert first.context_tokens is None
    with pytest.raises(ValueError):
        second.resume_from(first)
    _observe_counts(first, (20, 6, 2), (10, 6, 1))
    first.observe("item/started", {"item": {"type": "fileChange", "id": "1"}})
    assert first.context_tokens is None
    with pytest.raises(ValueError):
        second.resume_from(first)
    _observe_counts(first, (30, 7, 4), (10, 1, 2))
    assert first.context_tokens == 12
    with pytest.raises(ValueError):
        TurnMeter("test_engineer").resume_from(first)
    second.resume_from(first)
    with pytest.raises(ValueError):
        second.resume_from(first)
    _observe_counts(second, (38, 9, 6), (8, 2, 2))
    assert second.context_tokens == 10
    _report(second, 40, 9, 7)
    assert second.context_tokens is None


@pytest.mark.parametrize(
    ("total", "last", "writes"),
    [
        ((9, 5, 2), (1, 1, 1), 2),
        ((16, 3, 2), (6, 0, 1), 2),
        ((16, 7, 0), (6, 3, 1), 2),
        ((16, 7, 2), (6, 3, 1), 1),
        ((16, 7, 2), (6, 3, 1), 9),
        ((16, 7, 2), (5, 3, 1), 3),
        ((16, 7, 2), (6, 3, True), 3),
    ],
)
def test_resumed_turn_rejects_unverifiable_delta(
    total: tuple[int, int, int], last: tuple[int, int, int], writes: int
) -> None:
    first, second = TurnMeter(), TurnMeter()
    _observe_counts(first, (10, 4, 1), (10, 4, 1), 2)
    second.resume_from(first)
    _observe_counts(second, total, last, writes)
    assert not second.is_complete and not second.is_valid and second.context_tokens is None
    assert first.context_tokens == 11 and first.cache_write_input_tokens == 2


def test_resumed_first_delta_needs_last_even_after_duplicate() -> None:
    first, second = TurnMeter(), TurnMeter()
    _observe_counts(first, (10, 1, 2), (10, 1, 2))
    second.resume_from(first)
    _report(second, 10, 1, 2)
    assert second.is_valid and not second.samples
    _report(second, 60, 30, 5)
    assert not second.is_complete and not second.has_reliable_first and not second.samples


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


def test_role_cache_is_scoped_and_contains_no_text(tmp_path: Path) -> None:
    with measure_trial() as meters:
        first = start_meter("project_manager", "private-test\n甲\n通用")
        _report(first, 12, 5, 1)
        _report(first, 20, 12, 2)
        with measure_trial():
            nested = start_meter("direct", "private-test\n甲\n通用")
            assert nested.prefix_chars == nested.repeated_chars == 0
        second = start_meter("test_engineer", "private-test\n乙\n通用\n  ")
        total = dict(inputTokens=10, cachedInputTokens=1, outputTokens=2, cacheWriteInputTokens=4)
        second.observe("thread/tokenUsage/updated", {"tokenUsage": {"total": total}})
        result = _receipt()
        _record_stages(result, meters, tmp_path)
    assert result.cache_calls
    a, b = result.cache_calls
    assert (a.first_input_tokens, a.first_cached_input_tokens, a.responses) == (12, 5, 2)
    assert (a.cached_input_tokens, a.input_tokens, a.cache_write_input_tokens) == (12, 20, None)
    assert (b.role, b.prefix_chars, b.repeated_chars) == ("test_engineer", 13, 14)
    assert b.cache_write_input_tokens == 4
    assert "private-test" not in result.model_dump_json()
    assert "private-test" not in (tmp_path / "usage.json").read_text()
    assert TrialReceipt.model_validate_json(result.model_dump_json()) == result
    for change in (
        dict(role="secret"),
        dict(first_cached_input_tokens=13),
        dict(first_input_tokens=1),
        dict(responses=1),
        dict(first_elapsed_ms=99999),
        dict(prefix_chars=1),
        dict(repeated_chars=3),
        dict(cache_write_input_tokens=True),
        dict(prompt_chars=None),
        dict(cache_write_input_tokens=21),
        dict(cached_input_tokens=11),
        dict(extra=1),
    ):
        data = result.model_dump()
        data["cache_calls"][0].update(change)
        with pytest.raises(ValidationError):
            TrialReceipt.model_validate(data)


def test_old_cache_baseline_cannot_change_report(tmp_path: Path) -> None:
    with measure_trial() as meters:
        meter = start_meter("direct")
        _report(meter, 30, 5, 4)
        result = _receipt()
        _record_stages(result, meters, tmp_path)
    case = dict(
        id="t",
        title="题",
        requirement="验收",
        base="a" * 40,
        reference="b" * 40,
        direct=result.model_dump(exclude={"patch_sha256", "cache_calls"}),
        platform=None,
        red=1,
        green=1,
    )
    report = SweReport.model_validate(
        dict(id="swe-test", created="2026-01-01T00:00:00Z", version=1, model="demo", cases=[case])
    )
    raw = report.model_dump_json().encode()
    (tmp_path / REPORT_NAME).write_bytes(raw)
    path = tmp_path / f"swe-cache-{hashlib.sha256(raw).hexdigest()}.json"
    assert result.cache_calls
    call = result.cache_calls[0].model_dump()
    path.write_text(json.dumps([[call]]))
    view = read_swe(tmp_path).report
    assert view and view.cases[0].direct and view.cases[0].direct.cache_calls == result.cache_calls
    for invalid in ([], [None], [[call | {"role": "intent"}]], [[call | {"input_tokens": 31}]]):
        path.write_text(json.dumps(invalid))
        assert read_swe(tmp_path).report == report
    assert (tmp_path / REPORT_NAME).read_bytes() == raw


def test_incomplete_first_response_and_invalid_writes(tmp_path: Path) -> None:
    meter = TurnMeter()
    total = dict(inputTokens=30, cachedInputTokens=5, outputTokens=4)
    meter.observe("thread/tokenUsage/updated", {"tokenUsage": {"total": total, "last": {}}})
    result = _receipt()
    _record_stages(result, [meter], tmp_path)
    assert result.stages and result.cache_calls is None
    updates = TurnMeter()
    for written in (2, 8, 8):
        total["cacheWriteInputTokens"] = written
        updates.observe("thread/tokenUsage/updated", {"tokenUsage": {"total": total}})
    assert updates.cache_write_input_tokens == 8 and len(updates.samples) == 1
    total["cacheWriteInputTokens"] = 7
    updates.observe("thread/tokenUsage/updated", {"tokenUsage": {"total": total}})
    assert not updates.is_complete
    for invalid in (-1, True, 31):
        meter = TurnMeter()
        total["cacheWriteInputTokens"] = invalid
        meter.observe("thread/tokenUsage/updated", {"tokenUsage": {"total": total}})
        assert not meter.is_complete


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


@pytest.mark.parametrize("role", ["direct", "backend_developer"])
def test_tool_counts_include_mixed_calls_once_per_category(tmp_path: Path, role: str) -> None:
    meter = TurnMeter(role)
    command = "git status; git diff; Get-Content private-a; rg private-b; python -m pytest"
    # 日志保持三项上限；同一调用内还应识别后面的检索和验证。
    assert parse_command(command) == ("git", "git status、git diff、Get-Content")
    items = [
        {"type": "userMessage", "id": "u"},
        {"type": "commandExecution", "id": "1", "command": command},
        {"type": "commandExecution", "id": "2", "command": "Get-Content private-a"},
        {"type": "reasoning", "id": "r"},
    ]
    for item in items:
        meter.observe("item/started", {"item": item})
    _report(meter, 10, 2, 1)
    for item in items:
        meter.observe("item/completed", {"item": item})
    meter.observe("item/completed", {"item": {"type": "fileChange", "id": "3"}})
    _report(meter, 20, 6, 3)
    for kind in ("mcpToolCall", "webSearch", "agentMessage", "plan", "contextCompaction"):
        meter.observe("item/completed", {"item": {"type": kind, "id": kind}})
    _report(meter, 30, 8, 4)
    receipt = _receipt()
    _record_stages(receipt, [meter], tmp_path)
    assert receipt.tool_counts and receipt.tool_counts.model_dump() == dict(
        total=5, search=2, read=2, edit=1, verify=1, other=1
    )
    assert receipt.stages
    assert [(s.stage, s.responses, s.input_tokens) for s in receipt.stages] == [
        ("mixed", 2, 20),
        ("edit", 1, 10),
    ]
    assert TrialReceipt.model_validate_json(receipt.model_dump_json()) == receipt
    assert "private-" not in (tmp_path / "usage.json").read_text() + receipt.model_dump_json()


def test_tool_ids_scoped_to_call_and_official_actions_counted(tmp_path: Path) -> None:
    meters = [TurnMeter("project_manager"), TurnMeter("test_engineer")]
    for meter in meters:
        item = {
            "type": "commandExecution",
            "id": "same",
            "commandActions": [{"type": "listFiles"}, {"type": "search"}, {"type": "read"}],
        }
        meter.observe("item/completed", {"item": item})
        _report(meter, 15, 4, 2)
    receipt = _receipt()
    _record_stages(receipt, meters, tmp_path)
    assert receipt.tool_counts and receipt.tool_counts.model_dump() == dict(
        total=2, search=2, read=2, edit=0, verify=0, other=0
    )
    assert receipt.tool_trace
    assert [turn.role for turn in receipt.tool_trace] == [m.role for m in meters]
    assert all(len(turn.responses[0].tools) == 1 for turn in receipt.tool_trace)


@pytest.mark.parametrize("role", ["direct", "backend_developer"])
def test_response_tools_follow_start_despite_late_parallel_completion(
    tmp_path: Path, role: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 0
    monkeypatch.setattr("core.development.swe_usage.perf_counter_ns", lambda: now)
    meter = TurnMeter(role)
    command = dict(id="private-id", type="commandExecution", command="rg private-arg")
    edit = dict(id="private-edit", type="fileChange", changes=[{"diff": "private-diff"}])
    meter.observe("item/started", {"item": command})
    now = 3_000_000
    meter.observe("item/started", {"item": edit})
    _report(meter, 20, 4, 2)
    _report(meter, 20, 4, 2)
    now = 9_000_000
    meter.observe("item/completed", {"item": dict(edit, status="completed")})
    now = 12_000_000
    text = "private-中😊"
    meter.observe(
        "item/completed", {"item": dict(command, durationMs=7, exitCode=1, aggregatedOutput=text)}
    )
    meter.observe("item/completed", {"item": dict(command, durationMs=1, aggregatedOutput="")})
    _report(meter, 30, 8, 4)
    result = _receipt()
    _record_stages(result, [meter], tmp_path)
    assert result.tool_trace and result.tool_counts and result.tool_counts.total == 2
    first, last = result.tool_trace[0].responses
    assert first.stage == "mixed" and last.stage == "final" and not last.tools
    assert first.input_tokens == 20 and last.input_tokens == 10
    search, change = first.tools
    assert search.actions == ["rg"] and search.stages == ["search"]
    assert (search.status, search.elapsed_ms, search.timing) == ("failed", 7, "reported")
    assert (search.output_chars, search.output_bytes, search.estimated_tokens) == (10, 15, 3)
    assert (change.status, change.elapsed_ms, change.timing) == ("completed", 6, "observed")
    assert change.output_chars is change.output_bytes is change.estimated_tokens is None
    assert "private-" not in result.model_dump_json() + (tmp_path / "usage.json").read_text()
    assert TrialReceipt.model_validate_json(result.model_dump_json()) == result


def test_unobserved_empty_and_structured_tool_output(tmp_path: Path) -> None:
    meter = TurnMeter("direct")
    items: list[dict[str, Any]] = [
        dict(type="commandExecution", durationMs=0, aggregatedOutput="", exitCode=0),
        dict(type="commandExecution", durationMs=True, status="declined"),
        dict(type="mcpToolCall", result={"content": [{"type": "text", "text": "中文"}]}),
        dict(type="dynamicToolCall", contentItems=[{"type": "inputText", "text": "demo"}]),
        dict(type="dynamicToolCall", contentItems=[{"type": "inputImage", "imageUrl": "private"}]),
        dict(type="webSearch", results=[1, 2]),
        dict(type="collabAgentToolCall", agentsStates={"private": "private"}),
    ]
    for index, item in enumerate(items):
        meter.observe("item/completed", {"item": dict(item, id=str(index))})
    meter.observe("item/started", {"item": dict(type="fileChange", id="x")})
    _report(meter, 30, 8, 4)
    result = _receipt()
    _record_stages(result, [meter], tmp_path)
    assert result.tool_trace
    tools = result.tool_trace[0].responses[0].tools
    assert [tool.output_bytes for tool in tools] == [0, None, 6, 4, None, 5, None, None]
    assert tools[0].estimated_tokens == tools[0].elapsed_ms == 0
    assert tools[1].status == "declined" and tools[1].timing is None and tools[1].elapsed_ms is None
    assert tools[-1].status == "incomplete" and "private" not in result.model_dump_json()


@pytest.mark.parametrize(
    ("kind", "payload"),
    [
        (
            "mcpToolCall",
            {
                "result": {
                    "content": [
                        {"type": "image", "data": "private"},
                        {"type": "text", "text": "abc"},
                    ]
                }
            },
        ),
        (
            "dynamicToolCall",
            {
                "contentItems": [
                    {"type": "inputText", "text": "abc"},
                    {"type": "inputAudio", "audioUrl": "private"},
                ]
            },
        ),
    ],
)
def test_count_only_visible_text_and_prioritize_error(
    tmp_path: Path, kind: str, payload: dict[str, Any]
) -> None:
    meter = TurnMeter("direct")
    item = dict(payload, id="x", type=kind, status="completed", error={"message": "private"})
    meter.observe("item/completed", {"item": item})
    _report(meter, 30, 8, 4)
    result = _receipt()
    _record_stages(result, [meter], tmp_path)
    assert result.tool_trace
    tool = result.tool_trace[0].responses[0].tools[0]
    assert (tool.output_bytes, tool.output_chars, tool.estimated_tokens) == (3, 3, 1)
    assert tool.status == "failed" and "private" not in result.model_dump_json()


def test_unreliable_usage_does_not_invent_tool_association(tmp_path: Path) -> None:
    meter = TurnMeter("direct")
    _report(meter, 10, 2, 1)
    meter.observe("item/completed", {"item": dict(type="fileChange", id="x")})
    _observe_counts(meter, (30, 8, 4), (12, 5, 2))
    result = _receipt()
    _record_stages(result, [meter], tmp_path)
    assert result.tool_trace is None and result.tool_counts and result.tool_counts.edit == 1


@pytest.mark.parametrize("missing", [True, False])
def test_unidentified_tool_is_not_zero_and_preserves_stages(tmp_path: Path, missing: bool) -> None:
    meter = TurnMeter()
    if missing:
        meter.observe("item/started", {"item": {"type": "fileChange"}})
    _report(meter, 30, 8, 4)
    receipt = _receipt()
    _record_stages(receipt, [meter], tmp_path)
    assert receipt.stages and receipt.cache_calls
    if missing:
        assert "tool_counts" not in receipt.model_dump()
        assert "tool_trace" not in receipt.model_dump()
    else:
        assert receipt.tool_counts and not any(receipt.tool_counts.model_dump().values())


def test_invalid_and_partial_counts_are_not_estimated(tmp_path: Path) -> None:
    with measure_trial():
        meter = start_meter("intent", "甲" * 21, parts=_PARTS)
    _report(meter, 20, 12, 3)
    result = _receipt()
    _record_stages(result, [meter], tmp_path)
    assert result.stages is None
    assert not (tmp_path / "context.json").exists()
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
