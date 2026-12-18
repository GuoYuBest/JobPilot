"""自建 SWE 只读报告的可信边界及状态一致性。"""

import json
import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from workbench.monitor.backend import swe_api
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
