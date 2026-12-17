"""自建 SWE 只读报告的可信边界及状态一致性。"""

import json
import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from core.monitor.backend import create_app
from core.monitor.backend.swe_api import REPORT_NAME, SWE_PATH, SweReport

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
