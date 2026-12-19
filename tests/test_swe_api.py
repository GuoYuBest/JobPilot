"""自建 SWE 只读报告的可信边界及状态一致性。"""

import json
import logging
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend.config import DevelopmentLogSettings
from workbench.agents import Role
from workbench.evaluation import swe_trial
from workbench.evaluation.trial_metrics import TrialMetrics, trial_usage
from workbench.logger import (
    agent_call_context,
    configure_llm_logging,
    log_event,
    request_context,
    shutdown_llm_logging,
)
from workbench.logger.retrieval_metrics import measure_attempt, measure_trial_attempts, record_skip
from workbench.monitor.backend import swe_api
from workbench.monitor.backend.event_feed import iter_history
from workbench.monitor.backend.gemma_api import read_runtime
from workbench.monitor.backend.monitor_api import create_app
from workbench.monitor.backend.swe_api import (
    ARCHIVE_PREFIX,
    REPORT_NAME,
    SWE_HISTORY_PATH,
    SWE_PATH,
    Outcome,
    SweReport,
    ToolDetail,
    ToolResponse,
    read_swe_history,
)

_ORIGIN = "http://127.0.0.1:8765"
_HEADERS = {"Sec-Fetch-Site": "same-origin", "Origin": _ORIGIN}
_RESULT = dict(
    status="resolved",
    elapsed_ms=10,
    input_tokens=30,
    output_tokens=None,
    fixed=1,
    retained=2,
    request_id="a" * 32,
    reason="两组测试通过",
)
_CASE = dict(
    id="JP-001",
    title="模拟修复",
    requirement="仅供测试 private-test",
    base="a" * 40,
    reference="b" * 40,
    red=1,
    green=2,
    direct=None,
    platform=_RESULT,
)
_REPORT = dict(
    id="swe-local-1", model="fixture", created="2026-01-01T00:00:00Z", version=1, cases=[_CASE]
)
_STAGE = dict(
    stage="mixed",
    responses=1,
    elapsed_ms=10,
    input_tokens=30,
    cached_input_tokens=12,
    output_tokens=3,
)
_MEASURED = dict(_RESULT, output_tokens=3, stages=[_STAGE])
_TOOLS = dict(total=3, search=2, read=3, edit=0, verify=1, other=2)
_DETAIL = dict(
    kind="commandExecution",
    stages=["search", "read"],
    actions=["git grep", "Get-Content"],
    status="completed",
    elapsed_ms=6,
    timing="reported",
    output_bytes=10,
    output_chars=4,
    estimated_tokens=2,
)
_RESPONSE = {k: v for k, v in _STAGE.items() if k != "responses"} | {"tools": [_DETAIL]}
_TURN = dict(role="backend_developer", responses=[_RESPONSE])
_TRACED = dict(
    _MEASURED,
    tool_counts=dict(total=1, search=1, read=1, edit=0, verify=0, other=0),
    tool_trace=[_TURN],
)
_CALL = dict(
    role="backend_developer",
    responses=1,
    first_elapsed_ms=10,
    first_input_tokens=30,
    first_cached_input_tokens=12,
    input_tokens=30,
    cached_input_tokens=12,
    cache_write_input_tokens=None,
    prompt_chars=None,
    prefix_chars=None,
    repeated_chars=None,
)
_PHASE = dict(
    role="backend_developer",
    phase="task",
    responses=1,
    tools=1,
    elapsed_ms=10.4,
    input_tokens=30,
    output_tokens=3,
    cached_input_tokens=None,
)
_ACTION = dict(name="run_tests", calls=1, failed=0, elapsed_ms=6.52)
_GP = dict(
    model="gemma4:12b",
    assisted=True,
    phases=[_PHASE],
    actions=[_ACTION],
    diagnostics={"developer_padding_fixes": 0, "review_clean": True},
    repair_rounds=0,
)
_GP_RESULT = dict(_RESULT, output_tokens=3, gp=_GP)
_DIRECT_PHASE = dict(_PHASE, role="direct", phase="direct", cached_input_tokens=12)
_GP_DIRECT = dict(
    _TRACED,
    request_id=None,
    tool_trace=[dict(_TURN, role="direct")],
    gp=dict(model="gpt-test", assisted=False, phases=[_DIRECT_PHASE]),
)
_GP_CASE = dict(
    _CASE,
    id="GP-002",
    reference="b" * 64,
    materials="c" * 64,
    platform=_GP_RESULT,
    direct=_GP_DIRECT,
)
_GP_REPORT = dict(_REPORT, id="swe-gp-002-sample", cases=[_GP_CASE])


def test_gp_history_keeps_real_fractional_times_and_original_jp_shape(tmp_path: Path) -> None:
    archive = tmp_path / f"{ARCHIVE_PREFIX}{_GP_REPORT['id']}.json"
    archive.write_text(json.dumps(_GP_REPORT), encoding="utf8")
    (tmp_path / REPORT_NAME).write_text(json.dumps(_REPORT), encoding="utf8")
    with TestClient(create_app(tmp_path), base_url=_ORIGIN) as client:
        assert client.get(SWE_PATH, headers=_HEADERS).json() == {"report": _REPORT}
        history = client.get(SWE_HISTORY_PATH, headers=_HEADERS).json()
        assert history["skipped"] == 0 and history["reports"][0] == _REPORT
        case = history["reports"][1]["cases"][0]
        assert case["reference"] == "b" * 64 and case["materials"] == "c" * 64
        details = case["platform"]["gp"]
        assert details["assisted"] and details["diagnostics"]["developer_padding_fixes"] == 0
        assert details["phases"] == [_PHASE] and details["actions"] == [_ACTION]
        assert case["direct"]["tool_trace"] == _GP_DIRECT["tool_trace"]
        archive.write_text(json.dumps(_GP_REPORT).replace("run_tests", "private"), encoding="utf8")
        assert client.get(SWE_HISTORY_PATH, headers=_HEADERS).json() == {
            "reports": [_REPORT],
            "skipped": 1,
        }


def test_gp_legacy_missing_and_partial_measurements() -> None:
    partial = dict(_PHASE, phase=None, input_tokens=None, responses=None, tools=0)
    for phases, actions in (([], None), ([partial], [])):
        details = dict(model="fixture", assisted=False, phases=phases, actions=actions)
        result = dict(
            _GP_RESULT,
            gp=details,
            status="error",
            request_id=None,
            fixed=None,
            retained=None,
            input_tokens=None,
        )
        case = dict(_GP_CASE, id="GP-001", platform=result, direct=None)
        report = SweReport.model_validate(dict(_GP_REPORT, id="swe-gp-001-note", cases=[case]))
        platform = report.cases[0].platform
        assert platform and platform.gp and platform.gp.actions == actions
        assert platform.input_tokens is None
    SweReport.model_validate(dict(_GP_REPORT, cases=[dict(_GP_CASE, platform=None)]))


@pytest.mark.parametrize(
    "report",
    [
        dict(_GP_REPORT, id="swe-local-1"),
        dict(_GP_REPORT, id="swe-gp-001-sample"),
        dict(_GP_REPORT, cases=[_GP_CASE, _CASE]),
        dict(_GP_REPORT, cases=[_CASE]),
        dict(_REPORT, cases=[dict(_CASE, materials="c" * 64)]),
        dict(_REPORT, cases=[dict(_CASE, reference="d" * 64)]),
        dict(_REPORT, cases=[dict(_CASE, platform=_GP_RESULT)]),
        dict(_REPORT, cases=[dict(_CASE, id="GP-003")]),
        dict(_GP_REPORT, cases=[dict(_GP_CASE, materials=None)]),
        dict(_GP_REPORT, cases=[dict(_GP_CASE, materials="f" * 40)]),
        dict(_GP_REPORT, cases=[dict(_GP_CASE, reference="d" * 40)]),
        dict(_GP_REPORT, cases=[dict(_GP_CASE, base="c" * 64)]),
        dict(_GP_REPORT, cases=[dict(_GP_CASE, direct=None, platform=None)]),
        dict(_GP_REPORT, cases=[dict(_GP_CASE, platform=_RESULT)]),
        dict(_GP_REPORT, cases=[dict(_GP_CASE, platform=dict(_GP_RESULT, request_id=None))]),
        dict(_GP_REPORT, cases=[dict(_GP_CASE, direct=dict(_GP_DIRECT, request_id="a" * 32))]),
        dict(_GP_REPORT, id="swe-gp-001-test", cases=[dict(_GP_CASE, id="GP-001")]),
    ],
)
def test_gp_requires_separate_round_materials_and_outcomes(report: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        SweReport.model_validate(report)


@pytest.mark.parametrize(
    "change",
    [
        dict(assisted=False),
        dict(diagnostics={"review_clean": 1}),
        dict(diagnostics={"command": "private"}),
        dict(repair_rounds=-1),
        dict(phases=[dict(_PHASE, role="direct", phase="direct")]),
        dict(phases=[dict(_PHASE, phase="review")]),
        dict(phases=[dict(_PHASE, role="unknown", phase=None)]),
        dict(phases=[dict(_PHASE, input_tokens=None)]),
        dict(phases=[dict(_PHASE, input_tokens=31)]),
        dict(phases=[dict(_PHASE, output_tokens=4)]),
        dict(phases=[dict(_PHASE, cached_input_tokens=31)]),
        dict(phases=[dict(_PHASE, elapsed_ms=11.1)]),
        dict(phases=[dict(_PHASE, elapsed_ms=float("nan"))]),
        dict(phases=[dict(_PHASE, tools=None)]),
        dict(phases=[dict(_PHASE, tools=2)]),
        dict(phases=[dict(_PHASE, tools=2)], actions=[_ACTION, _ACTION]),
        dict(actions=[dict(_ACTION, failed=2)]),
        dict(actions=[dict(_ACTION, calls=0)], phases=[dict(_PHASE, tools=0)]),
        dict(actions=[dict(_ACTION, elapsed_ms=-1)]),
        dict(actions=[dict(_ACTION, name="private")]),
    ],
)
def test_gp_verified_stage_and_action_metrics(change: dict[str, object]) -> None:
    result = dict(_GP_RESULT, gp=_GP | change)
    with pytest.raises(ValidationError):
        SweReport.model_validate(dict(_GP_REPORT, cases=[dict(_GP_CASE, platform=result)]))


@pytest.mark.parametrize(
    "change",
    [
        dict(assisted=True),
        dict(diagnostics={}),
        dict(repair_rounds=0),
        dict(actions=[_ACTION]),
        dict(phases=[_PHASE]),
        dict(phases=[dict(_DIRECT_PHASE, responses=2)]),
        dict(phases=[dict(_DIRECT_PHASE, cached_input_tokens=11)]),
        dict(phases=[dict(_DIRECT_PHASE, tools=2)]),
    ],
)
def test_gp_direct_reconciles_with_available_swe_metrics(change: dict[str, object]) -> None:
    details = dict(model="fixture", assisted=False, phases=[_DIRECT_PHASE])
    result = dict(_GP_DIRECT, gp=details | change)
    with pytest.raises(ValidationError):
        SweReport.model_validate(dict(_GP_REPORT, cases=[dict(_GP_CASE, direct=result)]))


def test_direct_rejects_workbench_warmup_call() -> None:
    direct = dict(_MEASURED, request_id=None, cache_calls=[dict(_CALL, role="warmup")])
    with pytest.raises(ValidationError, match="调用角色与作答入口不符"):
        SweReport.model_validate(dict(_REPORT, cases=[dict(_CASE, direct=direct)]))


def test_tool_trace_both_sides_and_redaction(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    direct = dict(_TRACED, request_id=None, tool_trace=[dict(_TURN, role="direct")])
    platform = dict(_TRACED, cache_calls=[_CALL])
    report = dict(_REPORT, cases=[dict(_CASE, direct=direct, platform=platform)])
    file = tmp_path / REPORT_NAME
    file.write_text(json.dumps(report), encoding="utf8")
    with TestClient(create_app(tmp_path), base_url=_ORIGIN) as client:
        assert client.get(SWE_PATH, headers=_HEADERS).json() == {"report": report}
        assert client.get(SWE_HISTORY_PATH, headers=_HEADERS).json() == {
            "reports": [report],
            "skipped": 0,
        }
        file.write_text(
            json.dumps(report).replace('"git grep"', '"git grep private-command"'),
            encoding="utf8",
        )
        reply = client.get(SWE_PATH, headers=_HEADERS)
        assert reply.status_code == 503 and "private-command" not in reply.text
        assert client.get(SWE_HISTORY_PATH, headers=_HEADERS).json() == {
            "reports": [],
            "skipped": 1,
        }
    assert "private-command" not in caplog.text
    for arm, wrong in (("direct", _TRACED), ("platform", direct)):
        with pytest.raises(ValidationError):
            SweReport.model_validate(dict(_REPORT, cases=[_CASE | {arm: wrong}]))


def test_tool_subtypes_are_optional_redacted_and_match_stages() -> None:
    assert ToolDetail.model_validate(_DETAIL).model_dump() == _DETAIL
    assert ToolDetail.model_validate(dict(_DETAIL, subtypes=None)).model_dump() == _DETAIL
    current = dict(_DETAIL, subtypes=["text_search", "document", "config"])
    assert ToolDetail.model_validate(current).model_dump() == current
    for invalid in (
        [],
        ["document"],
        ["text_search", "lint"],
        ["document", "text_search", "document"],
        ["text_search", "document", "private-path.py"],
        ["text_search", "document", 0],
    ):
        with pytest.raises(ValidationError):
            ToolDetail.model_validate(dict(_DETAIL, subtypes=invalid))


def test_tool_trace_unknown_and_zero_are_distinct() -> None:
    legacy = Outcome.model_validate(_MEASURED)
    missing = Outcome.model_validate(dict(_MEASURED, tool_trace=None))
    assert legacy.model_dump_json() == missing.model_dump_json()
    assert "tool_trace" not in missing.model_dump()
    zero = dict(
        _MEASURED,
        stages=[dict(_STAGE, stage="final")],
        tool_counts=dict.fromkeys(_TOOLS, 0),
        tool_trace=[dict(_TURN, responses=[dict(_RESPONSE, stage="final", tools=[])])],
    )
    assert Outcome.model_validate(zero).model_dump() == zero
    for output in (None, 0):
        detail = dict(
            _DETAIL,
            kind="fileChange",
            stages=["edit"],
            actions=[],
            elapsed_ms=None,
            timing=None,
            output_bytes=output,
            output_chars=output,
            estimated_tokens=output,
        )
        assert ToolDetail.model_validate(detail).model_dump() == detail


@pytest.mark.parametrize(
    "change",
    [
        dict(kind="private-tool"),
        dict(kind="fileChange"),
        dict(stages=[]),
        dict(stages=["read", "read"]),
        dict(stages=["mixed"]),
        dict(actions=["git show", "git show"]),
        dict(actions=["git grep、Get-Content"]),
        dict(actions=["git grep private-command"]),
        dict(actions=["git show", "cat", "rg", "Get-Content"]),
        dict(status="private-status"),
        dict(timing="estimated"),
        dict(timing=None),
        dict(elapsed_ms=None),
        dict(elapsed_ms=True),
        dict(output_chars=None),
        dict(output_bytes=3),
        dict(output_bytes=17),
        dict(estimated_tokens=0),
        dict(estimated_tokens=2**53),
        dict(output_chars=0, output_bytes=0),
        dict(output="private-output"),
    ],
)
def test_tool_detail_rejects_untrusted_or_inconsistent_fields(change: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        ToolDetail.model_validate(_DETAIL | change)


def test_tool_trace_fields_required_and_aggregates_consistent() -> None:
    for key in _DETAIL:
        with pytest.raises(ValidationError):
            ToolDetail.model_validate({k: v for k, v in _DETAIL.items() if k != key})
    for key in _RESPONSE:
        with pytest.raises(ValidationError):
            ToolResponse.model_validate({k: v for k, v in _RESPONSE.items() if k != key})
    bad_responses: list[dict[str, object]] = [
        dict(stage="read"),
        dict(tools=[]),
        dict(input_tokens=29),
        dict(cached_input_tokens=13),
        dict(output_tokens=1),
        dict(elapsed_ms=9),
        dict(command="private-command"),
    ]
    for change in bad_responses:
        turn = dict(_TURN, responses=[_RESPONSE | change])
        with pytest.raises(ValidationError):
            Outcome.model_validate(dict(_TRACED, tool_trace=[turn]))
    bad_records: list[dict[str, object]] = [
        dict(tool_counts=None),
        dict(tool_counts=_TOOLS),
        dict(stages=None),
        dict(stages=[dict(_STAGE, stage="edit")]),
        dict(stages=[dict(_STAGE, responses=2)]),
        dict(tool_trace=[]),
        dict(tool_trace=[dict(_TURN, responses=[])]),
        dict(tool_trace=[dict(_TURN, role="assistant")]),
        dict(cache_calls=[dict(_CALL, role="project_manager")]),
        dict(cache_calls=[dict(_CALL, first_elapsed_ms=1)]),
    ]
    for change in bad_records:
        with pytest.raises(ValidationError):
            Outcome.model_validate(_TRACED | change)


def test_tool_trace_matches_each_turn_and_first_response() -> None:
    first = dict(_RESPONSE, elapsed_ms=7, input_tokens=20, cached_input_tokens=8, output_tokens=2)
    last = dict(_RESPONSE, elapsed_ms=3, input_tokens=10, cached_input_tokens=4, output_tokens=1)
    turn = dict(_TURN, responses=[first, last])
    call = dict(
        _CALL, responses=2, first_elapsed_ms=7, first_input_tokens=20, first_cached_input_tokens=8
    )
    record = dict(
        _MEASURED,
        stages=[dict(_STAGE, responses=2)],
        tool_counts=dict(total=2, search=2, read=2, edit=0, verify=0, other=0),
        tool_trace=[turn],
        cache_calls=[call],
    )
    assert Outcome.model_validate(record).model_dump() == record
    for change in (dict(first_input_tokens=19), dict(first_cached_input_tokens=7)):
        with pytest.raises(ValidationError):
            Outcome.model_validate(dict(record, cache_calls=[call | change]))
    with pytest.raises(ValidationError):
        Outcome.model_validate(dict(record, tool_trace=[dict(turn, responses=[last, first])]))


@pytest.mark.parametrize(
    ("turns", "responses", "tools", "valid"),
    [
        (64, 1, 1, True),
        (65, 1, 1, False),
        (1, 1025, 1, False),
        (2, 1024, 1, True),
        (3, 683, 0, False),
        (1, 8, 256, True),
        (1, 1, 257, False),
        (1, 9, 228, False),
    ],
)
def test_tool_trace_limits(turns: int, responses: int, tools: int, valid: bool) -> None:
    # 总量保持一致，单独验证每层的数量限制。
    total = turns * responses * tools
    stage = "mixed" if tools else "final"
    usage = dict(stage=stage, elapsed_ms=0, input_tokens=0, cached_input_tokens=0, output_tokens=0)
    row = dict(usage, tools=[_DETAIL] * tools)
    record = dict(
        _MEASURED,
        input_tokens=0,
        output_tokens=0,
        stages=[dict(usage, responses=turns * responses)],
        tool_counts=dict(total=total, search=total, read=total, edit=0, verify=0, other=0),
        tool_trace=[dict(_TURN, responses=[row] * responses)] * turns,
    )
    if valid:
        assert Outcome.model_validate(record).tool_trace
    else:
        with pytest.raises(ValidationError):
            Outcome.model_validate(record)


def test_tool_counts_distinguish_unknown_zero_and_overlapping_calls(tmp_path: Path) -> None:
    # 旧报告的摘要用于绑定离线缓存附件，缺测不能改变序列化结果。
    legacy = Outcome.model_validate(_MEASURED)
    missing = Outcome.model_validate(dict(_MEASURED, tool_counts=None))
    assert legacy.model_dump_json() == missing.model_dump_json()
    assert "tool_counts" not in missing.model_dump()
    assert Outcome.model_validate(dict(_RESULT, tool_counts=None)).model_dump() == _RESULT
    direct = dict(_MEASURED, request_id=None, tool_counts=dict.fromkeys(_TOOLS, 0))
    platform = dict(_MEASURED, tool_counts=_TOOLS)
    report = dict(_REPORT, cases=[dict(_CASE, direct=direct, platform=platform)])
    (tmp_path / REPORT_NAME).write_text(json.dumps(report), encoding="utf8")
    with TestClient(create_app(tmp_path), base_url=_ORIGIN) as client:
        assert client.get(SWE_PATH, headers=_HEADERS).json() == {"report": report}
        assert client.get(SWE_HISTORY_PATH, headers=_HEADERS).json() == {
            "reports": [report],
            "skipped": 0,
        }


@pytest.mark.parametrize(
    "counts",
    [
        {},
        {key: value for key, value in _TOOLS.items() if key != "other"},
        dict(_TOOLS, command="private-tool"),
        dict(_TOOLS, total=2),
        dict(_TOOLS, total=9),
        dict(_TOOLS, total=2**53, read=2**53),
        dict(_TOOLS, search=-1),
        dict(_TOOLS, edit=False),
        dict(_TOOLS, verify=1.0),
        dict(_TOOLS, other="2"),
        dict(_TOOLS, other=None),
    ],
)
def test_reject_invalid_tool_counts(counts: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Outcome.model_validate(dict(_MEASURED, tool_counts=counts))


def test_tool_counts_require_stages_even_when_zero() -> None:
    for result in (_RESULT, dict(_RESULT, stages=None)):
        with pytest.raises(ValidationError):
            Outcome.model_validate(dict(result, tool_counts=dict.fromkeys(_TOOLS, 0)))
    maximum = 2**53 - 1
    counts = dict(_TOOLS, total=maximum, read=maximum)
    assert Outcome.model_validate(dict(_MEASURED, tool_counts=counts)).tool_counts is not None


def test_same_origin_read_only_snapshot(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="uvicorn.monitor")
    with TestClient(create_app(tmp_path), base_url=_ORIGIN) as client:
        assert client.get(SWE_PATH).status_code == 403
        assert client.get(SWE_PATH, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
        assert client.get(SWE_PATH + "?path=x", headers=_HEADERS).status_code == 400
        assert client.post(SWE_PATH, json={}, headers=_HEADERS).status_code == 405
        assert client.get(SWE_PATH, headers=_HEADERS).json() == {"report": None}
        file = tmp_path / REPORT_NAME
        file.write_text(json.dumps(_REPORT), encoding="utf-8")
        reply = client.get(SWE_PATH, headers=_HEADERS)
        assert reply.headers["Cache-Control"] == "no-store"
        assert reply.json() == {"report": _REPORT}
        for raw in (
            b"{",
            b"\xff",
            b" " * (4 * 1024 * 1024) + b"{}",
            json.dumps(_REPORT | {"extra": "private-test"}).encode(),
            b'{"version":1,' + json.dumps(_REPORT).encode()[1:],
        ):
            file.write_bytes(raw)
            response = client.get(SWE_PATH, headers=_HEADERS)
            assert response.status_code == 503 and "private-test" not in response.text
        file.write_text(json.dumps(_REPORT), encoding="utf-8")
        (tmp_path / "link").hardlink_to(file)
        assert client.get(SWE_PATH, headers=_HEADERS).status_code == 503
    assert "route=/api/swe | status=503" in caplog.text and "private-test" not in caplog.text


def test_history_is_read_only_and_uses_latest_once(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    with TestClient(create_app(logs), base_url=_ORIGIN) as client:
        assert client.get(SWE_HISTORY_PATH).status_code == 403
        assert (
            client.get(SWE_HISTORY_PATH, headers={"Sec-Fetch-Site": "cross-site"}).status_code
            == 403
        )
        assert client.get(SWE_HISTORY_PATH + "?id=other", headers=_HEADERS).status_code == 400
        assert client.post(SWE_HISTORY_PATH, json={}, headers=_HEADERS).status_code == 405
        assert client.get(SWE_HISTORY_PATH, headers=_HEADERS).json() == {
            "reports": [],
            "skipped": 0,
        }
        assert not logs.exists()
        logs.mkdir()
        latest = _REPORT | {"created": "2026-01-01T00:00:00.111+00:00"}
        old = _REPORT | {"id": "swe-old"}
        (logs / REPORT_NAME).write_text(json.dumps(latest), encoding="utf8")
        for row in (_REPORT, old):
            (logs / f"{ARCHIVE_PREFIX}{row['id']}.json").write_text(
                json.dumps(row), encoding="utf8"
            )
        (logs / "report.json").write_text("unrelated", encoding="utf8")
        reply = client.get(SWE_HISTORY_PATH, headers=_HEADERS)
        assert reply.status_code == 200 and reply.headers["Cache-Control"] == "no-store"
        assert reply.json() == {"reports": [latest, old], "skipped": 0}
        assert client.get(SWE_PATH, headers=_HEADERS).json() == {"report": latest}


def test_bad_archives_do_not_hide_other_rounds(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    raw = json.dumps(_REPORT)
    archive = tmp_path / f"{ARCHIVE_PREFIX}swe-local-1.json"
    archive.write_text(raw, encoding="utf8")
    (tmp_path / REPORT_NAME).write_bytes(b"invalid")
    (tmp_path / f"{ARCHIVE_PREFIX}swe-other.json").write_text(raw, encoding="utf8")
    (tmp_path / f"{ARCHIVE_PREFIX}swe-duplicate.json").write_text(
        '{"id":"swe-duplicate",' + raw[1:], encoding="utf8"
    )
    (tmp_path / f"{ARCHIVE_PREFIX}swe-big.json").write_bytes(b" " * (4 * 1024**2 + 1))
    (tmp_path / f"{ARCHIVE_PREFIX}swe-link.json").hardlink_to(tmp_path / REPORT_NAME)
    with TestClient(create_app(tmp_path), base_url=_ORIGIN) as client:
        reply = client.get(SWE_HISTORY_PATH, headers=_HEADERS)
        assert reply.json() == {"reports": [_REPORT], "skipped": 5}
        archive.unlink()
        assert client.get(SWE_HISTORY_PATH, headers=_HEADERS).json() == {
            "reports": [],
            "skipped": 5,
        }
    assert "private-test" not in caplog.text


def test_history_budget_reserves_latest_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = json.dumps(_REPORT).encode()
    (tmp_path / REPORT_NAME).write_bytes(raw)
    (tmp_path / f"{ARCHIVE_PREFIX}swe-old.json").write_bytes(
        json.dumps(_REPORT | {"id": "swe-old"}).encode()
    )
    monkeypatch.setattr(swe_api, "_HISTORY_BYTES", len(raw))
    assert read_swe_history(tmp_path).model_dump() == {"reports": [_REPORT], "skipped": 1}


@pytest.mark.parametrize(
    "changes",
    [
        {"fixed": 0},
        {"retained": 3},
        {"status": "unresolved"},
        {"input_tokens": -1},
        {"elapsed_ms": True},
        {"request_id": "not-a-request"},
    ],
)
def test_reject_conflicting_evidence(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        SweReport.model_validate(_REPORT | {"cases": [_CASE | {"platform": _RESULT | changes}]})


def test_reject_duplicates_and_invalid_dates() -> None:
    for changes in ({"cases": [_CASE, _CASE]}, {"created": "2026-02-30T00:00:00Z"}):
        with pytest.raises(ValidationError):
            SweReport.model_validate(_REPORT | changes)


def test_swe_assist_archive_and_history(tmp_path: Path) -> None:
    published = dict(_REPORT, model="runtime[JP-001] / base=fixture")
    folder = tmp_path / "output/tests/swe-local-1"
    results = folder / "JP-001-platform"
    results.mkdir(parents=True)
    rid = "a" * 32
    archive = TrialMetrics.start(folder, "JP-001", "standard", True)
    archive.request_id = rid
    archive.conditions.retrieval = "gemma_code"
    role = Role.BACKEND_DEVELOPER
    configure_llm_logging(DevelopmentLogSettings(directory=tmp_path))
    try:
        with measure_trial_attempts(runtime=True) as attempts, request_context(rid):
            log_event("request.started", "开始")
            record_skip("file_exact")
            record_skip("search_short", role)
            record_skip("search_short", role)
            with measure_attempt("keywords", None) as record:
                assert record
                record(19)
            with pytest.raises(RuntimeError), measure_attempt("locate", None):
                raise RuntimeError("模拟失败，无用量")
            with agent_call_context(rid, role):
                with measure_attempt("filter", None) as record:
                    assert record
                    record(31)
                log_event("retrieval.search_selected", "已筛选", role=role)
                log_event(
                    "retrieval.delivered", "已送达", role=role, before_tokens=30, after_tokens=8
                )
                log_event("retrieval.reread", "完整重查", role=role, after_tokens=29)
            log_event("request.finished", "结束")
    finally:
        shutdown_llm_logging()
    ordinary = read_runtime(tmp_path)
    assert (
        not ordinary.requests and not ordinary.skips and not any(s.calls for s in ordinary.stages)
    )
    events = [e for e in iter_history(tmp_path) if e]
    assert trial_usage(events[:-1], rid, attempts, runtime=True) is None
    assert trial_usage(events[1:], rid, attempts, runtime=True) is None
    assert trial_usage(events, "b" * 32, attempts, runtime=True) is None
    assert trial_usage(events, rid, attempts[:-1], runtime=True) is None
    assert trial_usage([*events[:-1], *events[-2:]], rid, attempts, runtime=True) is None
    assert trial_usage(events, rid, attempts, runtime=True)
    assert trial_usage(events, rid, attempts[1:], runtime=True) is None
    assert trial_usage(events, rid, attempts) is None
    zero = trial_usage([events[0], events[-1]], rid, [], runtime=True)
    assert zero and zero.skips == {}
    inactive = trial_usage([events[0], events[-1]], rid, [])
    assert inactive and all(not x.calls for x in inactive.stages)
    with patch.object(swe_trial, "get_llm_log_directory", return_value=tmp_path):
        swe_trial._tokens(rid, archive, attempts)
    usage = archive.gemma_usage
    assert usage and usage.measured == usage.rereads == 1
    assert usage.skips == {"file_exact": 1, "search_short": 2}
    for invalid in ({"file_exact": 0}, {"raw": 1}, {"file_exact": True}):
        with pytest.raises(ValidationError):
            type(usage).model_validate({**usage.model_dump(), "skips": invalid})
    assert usage.before_tokens - usage.after_tokens - usage.reread_tokens == -7
    assert [s.calls for s in usage.stages] == [1, 1, 1]
    assert [s.failures for s in usage.stages] == [0, 1, 0]
    assert [s.usage_reports for s in usage.stages] == [1, 0, 1]
    assert [s.known_tokens for s in usage.stages] == [19, 0, 31]
    (results / "metrics.json").write_text(archive.model_dump_json(), encoding="utf8")
    (tmp_path / REPORT_NAME).write_text(json.dumps(published), encoding="utf8")
    with TestClient(create_app(tmp_path), base_url=_ORIGIN) as client:
        report = client.get(SWE_PATH, headers=_HEADERS).json()["report"]
        assert client.get(SWE_HISTORY_PATH, headers=_HEADERS).json()["reports"] == [report]
        assert report["cases"][0]["platform"]["gemma_assist"] == {
            "mode": "gemma_code",
            "policy": "runtime",
            "usage": usage.model_dump(),
        }
    # API 的补充数据不能由原报告自报。
    with pytest.raises(ValidationError):
        SweReport.model_validate(report)
    with pytest.raises(ValidationError):
        type(usage).model_validate({**usage.model_dump(), "measured": 0})
    assert json.loads((tmp_path / REPORT_NAME).read_bytes()) == published


def test_swe_assist_legacy_and_mismatched_archive(tmp_path: Path) -> None:
    folder = tmp_path / "output/tests/swe-local-1"
    dest = folder / "JP-001-platform"
    dest.mkdir(parents=True)
    archive = TrialMetrics.start(folder, "JP-001", "standard", False)
    archive.conditions.retrieval = "static"
    archive.request_id = "a" * 32
    path = dest / "metrics.json"
    (tmp_path / REPORT_NAME).write_text(json.dumps(_REPORT), encoding="utf8")
    with TestClient(create_app(tmp_path), base_url=_ORIGIN) as client:
        path.write_text(archive.model_dump_json(), encoding="utf8")
        report = client.get(SWE_PATH, headers=_HEADERS).json()["report"]
        assert report["cases"][0]["platform"]["gemma_assist"] == {
            "mode": "static",
            "policy": "fixed",
            "usage": None,
        }
        for field, bad in (("request_id", "b" * 32), ("case", "JP-002"), ("round_id", "swe-other")):
            path.write_text(json.dumps({**archive.model_dump(), field: bad}), encoding="utf8")
            assert client.get(SWE_PATH, headers=_HEADERS).json() == {"report": _REPORT}
        path.write_text(archive.model_dump_json(), encoding="utf8")
        (dest / "continuation").mkdir()
        assert client.get(SWE_PATH, headers=_HEADERS).json() == {"report": _REPORT}
