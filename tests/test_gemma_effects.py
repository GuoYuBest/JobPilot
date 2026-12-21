"""用临时采集库和模拟模型走日常调用、签收、审核及统计接口。"""

import sqlite3
from contextlib import closing
from pathlib import Path
from time import time
from unittest.mock import Mock, patch

import pytest
import test_candidate_review as cli
import test_capture_desktop as desk
from fastapi.testclient import TestClient
from langchain_core.messages import HumanMessage, SystemMessage
from test_candidate_api import _HEADERS
from test_candidate_api import client as client
from test_candidate_review import path as path
from test_capture_desktop import model as model
from test_capture_material import _answer

from backend.config.settings import CaptureSettings
from workbench.capture import decisions, sample_store
from workbench.capture.session import capture_request, development_cli
from workbench.knowledge import gemma, sources
from workbench.logger import request_context
from workbench.models import query_features
from workbench.monitor.backend.gemma_effects import read_gemma_effects

_URL = "/api/rag/effects"


def test_expansion_through_api_and_revoke(path: Path, client: TestClient) -> None:
    client.headers.update(_HEADERS)
    rows = client.get(_URL).json()["windows"][0]["gemma"]["rows"]
    assert not path.exists()
    assert [r["stage"] for r in rows] == [*"abcde", "de", *"fghi", "desktop_b"]
    assert all(row["hit_rate"] is None and row["adoption_rate"] is None for row in rows)
    with (
        request_context(cli._RID),
        development_cli(),
        capture_request(CaptureSettings(), cli._RID, resume=False, excluded=False) as scope,
        patch("workbench.capture.session._revision", return_value="a" * 40),
        patch.object(gemma, "is_request_tracked", return_value=True),
        patch.object(sources, "match_corrections", side_effect=[{"R6"}, set(), OSError()]),
        patch.object(query_features, "_open_client") as llm,
    ):
        assert scope
        scope.begin(resume=False, chat=True, build=None)
        invoke = llm.return_value.__enter__.return_value.invoke
        invoke.return_value = _answer('["charge"]')
        for action in ("applied", "unused", "applied"):
            assert query_features.extract_features("private card", for_code=True) == ("charge",)
            decisions.mark(decisions.latest("a"), action)
        assert invoke.call_count == 3
        assert not client.get(_URL).json()["windows"][0]["gemma"]["rows"][0]["queries"]
        scope.finalize("routed", None, 0)
    assert not scope.failed
    response = client.get(_URL)
    assert "private" not in response.text and cli._RID not in response.text
    row = response.json()["windows"][0]["gemma"]["rows"][0]
    assert row["queries"] == 2 and row["errors"] == 1 and row["hit_rate"] == 0.5
    assert row["matched"] == row["provided"] == row["feedback"] == row["adopted"] == 1
    assert row["adoption_rate"] == 1 and row["with_hint"]["correction_rate"] is None
    assert row["without_hint"]["calls"] == 1
    entry = next(
        x
        for x in cli._call("list")["items"]
        if cli._call("show", x["id"])["source"]["result"]["lookup"] == "provided"
    )
    key = entry["id"]
    proposal = cli._call(
        "propose",
        key,
        body={**cli._PROPOSE, "answer": '["payment"]', "version": entry["version"]},
    )
    approved = cli._call("verify", key, body={**cli._PASS, "version": proposal["version"]})
    before = path.read_bytes()
    with sample_store.open_samples():
        group = client.get(_URL).json()["windows"][0]["gemma"]["rows"][0]["with_hint"]
    assert path.read_bytes() == before
    assert group == {"calls": 1, "reviewed": 1, "corrected": 1, "correction_rate": 1}
    cli._call(
        "reject", key, body={"version": approved["version"], "reviewer": "丙", "reason": "撤回"}
    )
    assert read_gemma_effects([30], time())[30].rows[0].with_hint.reviewed == 0


def test_uses_by_stage_and_windows(path: Path) -> None:
    with (
        request_context(cli._RID),
        development_cli(),
        capture_request(CaptureSettings(), cli._RID, resume=False, excluded=False) as scope,
        patch("workbench.capture.session._revision", return_value="a" * 40),
        patch.object(gemma, "is_eligible", return_value=True),
        patch.object(gemma, "select_reference") as select,
    ):
        assert scope
        scope.begin(resume=False, chat=False, build=None)

        def call(stage: decisions.Stage, *uses: decisions.Use, fit: bool = True) -> None:
            kind: decisions.Kind | None = (
                "read" if stage == "g" else "handoff" if stage == "h" else None
            )
            select.return_value = gemma._prefix("G1", gemma._action(stage))
            with decisions.decision(stage, ["private"], kind=kind) as record:
                prefix = decisions.pending_reference() if fit else ""
                decisions.invoking([SystemMessage(prefix + "规则"), HumanMessage("private")])
                decisions.received(_answer("[]"))
                record.choose()
            for use in uses:
                decisions.mark(record.key, use)

        call("b", "applied", fit=False)
        call("c", "applied", "rejected")
        call("c", "applied", "delivered", "reread")
        call("de", "applied", "applied")
        call("f", "unused")
        call("g", "prepared")
        call("g", "prepared", "delivered")
        call("h", "prepared")
        call("i", "prepared")
        scope.finalize("routed", None, 0)
    now = time()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE runs SET started_at = ?", (now - 10 * 86400,))
    windows = read_gemma_effects([30, 7], now)
    assert not any(row.queries for row in windows[7].rows)
    rows = {r.stage: r for r in windows[30].rows}
    assert rows["b"].matched == 1 and not rows["b"].provided and not rows["b"].without_hint.calls
    assert rows["c"].adoption_rate == 0.5 and rows["c"].feedback == 2
    assert rows["de"].queries == rows["de"].adopted == 1
    assert rows["d"].queries == rows["e"].queries == 0
    assert rows["f"].adoption_rate == 0 and rows["i"].adoption_rate is None
    assert rows["g"].provided == 2 and rows["g"].feedback == rows["h"].adopted == 1


def test_desktop_is_separate(model: Mock) -> None:
    with patch.object(sources, "match_corrections", return_value={"R1"}):
        desk._call("finish", desk._start())
    rows = read_gemma_effects([30], time())[30].rows
    assert rows[-1].stage == "desktop_b" and rows[-1].provided == 1
    assert rows[-1].adoption_rate is None and not rows[1].queries


@pytest.mark.parametrize("lookup", ["skipped", "miss", "legacy", "provided", "bad"])
def test_failure_and_invalid_sources(path: Path, lookup: str) -> None:
    cli._capture(None)
    with closing(sqlite3.connect(path)) as db, db:
        if lookup == "legacy":
            db.execute("UPDATE records SET record=json_remove(record,'$.lookup')")
        else:
            db.execute(
                "UPDATE records SET record=json_set(record,'$.lookup',?) "
                "WHERE json_extract(record,'$.event')='result'",
                (lookup,),
            )
    result = read_gemma_effects([30], time())[30]
    assert result.invalid == int(lookup in ("bad", "provided"))
    row = next(r for r in result.rows if r.stage == "g")
    assert row.queries == row.failed == int(lookup == "miss")
    assert row.legacy == int(lookup == "legacy") and row.skipped == int(lookup == "skipped")
    assert row.adoption_rate is None


def test_unavailable_samples_do_not_hide_queries(client: TestClient, path: Path) -> None:
    path.write_bytes(b"private")
    response = client.get(_URL, headers=_HEADERS)
    assert response.status_code == 200 and "private" not in response.text
    window = response.json()["windows"][0]
    assert window["gemma"] == {"unavailable": True, "invalid": 0, "rows": []}
    assert window["total"]["queries"] == 0


@pytest.mark.parametrize(
    "prefix",
    ["【Gemma 经验 v1/NOTREAL】", gemma._prefix("G1", "locate"), gemma._prefix("R6", "select")],
)
def test_unrecognised_or_wrong_stage_hint_is_not_evidence(path: Path, prefix: str) -> None:
    cli._capture("[]")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "UPDATE records SET record=json_set(record,'$.lookup','provided',"
            "'$.messages[0].content',?) WHERE json_extract(record,'$.event')='result'",
            (prefix + "规则",),
        )
    result = read_gemma_effects([30], time())[30]
    assert result.invalid == 1 and not any(row.queries for row in result.rows)
