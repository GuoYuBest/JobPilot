"""自建 SWE 只读报告的可信边界及状态一致性。"""

import json
import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from core.monitor.backend import create_app, swe_api
from core.monitor.backend.swe_api import (
    ARCHIVE_PREFIX,
    REPORT_NAME,
    SWE_HISTORY_PATH,
    SWE_PATH,
    SweReport,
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
