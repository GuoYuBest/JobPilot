"""使用隔离回执、模拟开发日志核对检索观察统计，不接触真实模型或工作区。"""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from time import time
from unittest.mock import Mock, patch

import test_development as dev
from fastapi.testclient import TestClient
from test_candidate_api import _HEADERS, _ORIGIN
from test_candidate_api import client as client
from test_candidate_review import path as path
from test_capture_workflow import cli_fixture as cli_fixture
from test_capture_workflow import samples as samples
from test_knowledge import _Local
from test_knowledge import model as model

from workbench.agents import Role
from workbench.capture import session
from workbench.knowledge import runtime, sources, usage
from workbench.monitor.backend.monitor_api import create_app
from workbench.monitor.backend.rag_effects import read_effects
from workbench.workflow.entry import ChatRequest, run_development

_URL = "/api/rag/effects"


def test_scope_and_missing_storage(client: TestClient, path: Path) -> None:
    assert client.get(_URL).status_code == 403
    client.headers.update(_HEADERS)
    assert client.get(_URL + "?days=7").status_code == 400
    assert client.get(_URL, headers={"Origin": "https://example.org"}).status_code == 403
    assert client.post(_URL).status_code == 415
    assert client.post(_URL, json={}).status_code == 405
    with patch("workbench.knowledge.search.read") as lookup:
        response = client.get(_URL)
        lookup.assert_not_called()
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    summary = response.json()["windows"][0]
    assert summary["total"]["queries"] == 0 and summary["total"]["hit_rate"] is None
    assert summary["all"]["recurrence"] == {"value": None, "n": 0}
    assert not usage.home(create=False).exists()
    with TestClient(create_app(path.parent), base_url=_ORIGIN, headers=_HEADERS) as isolated:
        assert isolated.get(_URL).status_code == 503
    (usage.home() / "usage.sqlite3").write_bytes(b"private")
    failure = client.get(_URL)
    assert failure.status_code == 503 and "private" not in failure.text


def test_legacy_feedback_windows_and_read_only_refresh(client: TestClient, path: Path) -> None:
    guide = sources._guides()[0][0]
    owner = session.alias("desktop-private")
    db_path = usage.home() / "usage.sqlite3"
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("""CREATE TABLE usage(id TEXT PRIMARY KEY,owner TEXT NOT NULL,
             created REAL NOT NULL,versions TEXT NOT NULL,provided INTEGER NOT NULL,
             result TEXT,selected TEXT,vote TEXT)""")
        for n, age in enumerate((9, 40)):
            db.execute(
                "INSERT INTO usage VALUES(?,?,?,?,1,NULL,?,?)",
                (
                    str(n) * 32,
                    owner,
                    time() - age * 86400,
                    json.dumps({guide.id: guide.version}),
                    guide.version,
                    "helpful",
                ),
            )
    before = db_path.read_bytes()
    client.headers.update(_HEADERS)
    legacy = client.get(_URL).json()["windows"][0]["desktop"]
    assert legacy["adoption_rate"] == 1 and legacy["queries"] == 1 and legacy["latency_ms"] is None
    assert db_path.read_bytes() == before
    ignored = usage.record(owner, [guide], provided=True, latency_ms=3)
    usage.respond(owner, ignored, None, "unused")
    used = usage.record(owner, [guide], provided=True, latency_ms=0)
    usage.respond(owner, used, guide, "unhelpful")
    usage.record(owner, [guide], provided=True)
    usage.record(owner, [], provided=False, latency_ms=6)
    usage.record(session.alias("separate"), [guide], provided=False, result="completed")
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute(
            "INSERT INTO usage VALUES(?,?,?,'private',0,NULL,NULL,NULL,NULL)",
            ("bad", owner, time()),
        )
    before = db_path.read_bytes()
    first = client.get(_URL)
    body = first.json()
    assert body["invalid"] == 1 and "private" not in first.text and owner not in first.text
    assert guide.id not in first.text and guide.version not in first.text
    full, week = body["windows"]
    assert full["desktop"]["feedback"] == 3 and full["desktop"]["adoption_rate"] == 2 / 3
    assert full["desktop"]["helpful"] == full["desktop"]["unhelpful"] == 1
    assert full["desktop"]["latency_ms"] == 3 and full["desktop"]["timed"] == 3
    assert week["desktop"]["queries"] == 4 and week["desktop"]["adoption_rate"] == 0.5
    assert full["total"]["hit_rate"] == 5 / 6
    assert full["workbench"]["matched"] == 1 and full["workbench"]["provided"] == 0
    assert full["unlinked"] == 1 and not full["all"]["tasks"]
    assert client.get(_URL).json()["windows"] == body["windows"]
    assert db_path.read_bytes() == before
    with patch("workbench.monitor.backend.rag_effects.iter_history", side_effect=OSError):
        partial = client.get(_URL).json()
        assert partial["history_unavailable"] and partial["windows"][0]["total"] == full["total"]


def test_return_only_match_and_repeated_defect(
    samples: Path, cli_fixture: Mock, model: _Local
) -> None:
    finding = json.loads(dev._defects(1, review=True))
    finding["defects"][0]["problem"] = "浏览器连接占满，列表读取超时"
    repair = (json.dumps(finding), dev._completed("修复"), dev._PASSED)
    dev._set_replies(
        cli_fixture,
        dev._decision("execution", Role.BACKEND_DEVELOPER),
        json.dumps(dev._DOCUMENT),
        dev._development_plan(dev._BACKEND_TASK),
        dev._completed("初版"),
        dev._PASSED,
        *repair,
        *repair,
        dev._AUDIT,
    )
    with session.development_cli(), runtime.development_knowledge():
        result = run_development(ChatRequest(text="行星海洋生物"), execute=True)
    assert result.status == "routed" and result.request_id
    directory = samples.parent
    report = read_effects(directory).windows[0]
    assert report.workbench.queries == 3 and report.workbench.provided == 2
    assert report.not_provided.tasks == 1 and report.provided.tasks == 0
    assert report.all.first_pass.value == 0 and report.all.recurrence.value == 1
    assert report.all.repairs.value == 2 and report.all.elapsed_ms.n == 1
    assert report.all.tokens.n == 0 and report.unlinked == 0
    logfile = directory / "llm.jsonl"
    lines = []
    for line in logfile.read_text("utf8").splitlines():
        row = json.loads(line)
        lines.append(row)
        if row["event"] in ("agent.started", "intent.started"):
            lines.append(dict(row, event="turn.started"))
            lines.append(
                dict(
                    row,
                    event="turn.completed",
                    input_tokens=12,
                    output_tokens=3,
                    cached_input_tokens=8,
                )
            )

    def write_logs() -> None:
        logfile.write_text("".join(json.dumps(row) + "\n" for row in lines), "utf8")

    write_logs()
    scored = read_effects(directory).windows[0].all
    assert scored.tokens.value == 15 * sum(row["event"] == "turn.started" for row in lines)
    full = lines
    review = next(
        r["agent_call_id"]
        for r in reversed(full)
        if r["event"] == "agent.started" and r["role"] == "code_reviewer"
    )
    lines = [r for r in full if r.get("agent_call_id") != review]
    write_logs()
    partial = read_effects(directory).windows[0].all
    assert partial.tokens.n == 0 and partial.elapsed_ms.n == 1 and partial.repairs.value == 2
    lines = [
        r for r in full if r.get("agent_call_id") != review or not r["event"].startswith("turn.")
    ]
    write_logs()
    assert read_effects(directory).windows[0].all.tokens.n == 0
    lines = full
    next(r for r in lines if r["event"] == "turn.completed").pop("output_tokens")
    write_logs()
    assert read_effects(directory).windows[0].all.tokens.n == 0
    next(
        r for r in lines if r["event"] == "agent.started" and r["role"] == "backend_developer"
    ).pop("agent_call_id")
    write_logs()
    missing = read_effects(directory).windows[0]
    assert missing.unlinked == 3 and not missing.all.tasks


def test_lost_first_developer_never_reassigns_group(
    samples: Path, cli_fixture: Mock, model: _Local
) -> None:
    dev._set_replies(
        cli_fixture,
        dev._decision("execution", Role.BACKEND_DEVELOPER, Role.FRONTEND_DEVELOPER),
        json.dumps(dev._DOCUMENT),
        dev._development_plan(
            dev._BACKEND_TASK, {**dev._BACKEND_TASK, "role": Role.FRONTEND_DEVELOPER}
        ),
        dev._completed("后端"),
        dev._completed("前端"),
        dev._PASSED,
        dev._AUDIT,
    )
    with session.development_cli(), runtime.development_knowledge():
        result = run_development(ChatRequest(text="浏览器连接占满"), execute=True)
    assert result.status == "routed"
    directory = samples.parent
    with closing(sqlite3.connect(usage.home() / "usage.sqlite3")) as db, db:
        db.execute("UPDATE usage SET provided=0 WHERE rowid=(SELECT min(rowid) FROM usage)")
    before = read_effects(directory).windows[0]
    assert before.not_provided.tasks == 1 and before.workbench.provided == 1
    logfile = directory / "llm.jsonl"
    events = [json.loads(line) for line in logfile.read_text("utf8").splitlines()]
    logfile.write_text(
        "".join(
            json.dumps(r) + "\n"
            for r in events
            if not (r["event"] == "agent.started" and r["role"] == "backend_developer")
        ),
        "utf8",
    )
    after = read_effects(directory).windows[0]
    assert not after.all.tasks and not after.provided.tasks and after.unlinked == 2
