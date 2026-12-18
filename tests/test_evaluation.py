"""从模拟日志核对本地评测、轮转保留、版本隔离和只读界面。"""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from workbench.evaluation import benchmark
from workbench.evaluation.evaluation_store import BenchmarkRun, evaluate_history, save_benchmark
from workbench.monitor.backend.monitor_api import create_app
from workbench.monitor.backend.monitor_events import MonitorEvent

_ORIGIN = "http://127.0.0.1:8765"
_HEADERS = {"sec-fetch-site": "same-origin"}
_DEV = "backend_developer"
_TEST = "test_engineer"
_REVIEW = "code_reviewer"


def _event(name: str, rid: str = "fixture", **fields: object) -> str:
    return (
        json.dumps(
            {
                "request_id": rid,
                "event": name,
                "level": "INFO",
                "timestamp": "2026-12-16T23:59:58+08:00",
                "message": "PRIVATE",
                "prompt": "PRIVATE",
                **fields,
            }
        )
        + "\n"
    )


def _report(role: str) -> str:
    return _event("agent.started", role=role) + _event(
        "execution.report", role=role, status="completed"
    )


def _finish() -> str:
    return _event("request.finished", intent="execution", status="routed", elapsed_ms=234.5)


def test_history_records_role_totals_and_distinguishes_verification(tmp_path: Path) -> None:
    path = tmp_path / "llm.jsonl"
    path.write_text(
        _event("request.started", build_id="a" * 16)
        + _report(_DEV)
        + _event("model.completed", role=_DEV, elapsed_ms=45)
        + _event("chain.completed", role=_DEV, elapsed_ms=50)
        + _event(
            "turn.completed",
            role=_DEV,
            input_tokens=100,
            output_tokens=50,
            cached_input_tokens=80,
            reasoning_output_tokens=20,
        )
        + _event("agent.started", role=_TEST)
        + _event("agent.defects", role=_TEST)
        + _report(_DEV)
        + _event("chain.completed", role=_DEV, elapsed_ms=60)
        + _event("agent.repair.completed", role=_DEV)
        + _event("turn.completed", role=_DEV, input_tokens=10, output_tokens=5)
        + _report(_TEST)
        + _report(_REVIEW)
        + _finish(),
        encoding="utf-8",
    )
    (score,) = evaluate_history(tmp_path).requests
    assert score.first_pass is False and score.outcome == "verified"
    assert score.build_id == "a" * 16
    assert (score.returns, score.repairs, score.repair_tokens) == (1, 1, 15)
    assert (score.elapsed_ms, score.tokens) == (234.5, 165)
    role = score.roles[0]
    assert (role.calls, role.chain_ms, role.last_ms, role.tokens) == (2, 110, 60, 165)
    assert b"PRIVATE" not in (tmp_path / "evaluation.sqlite3").read_bytes()


@pytest.mark.parametrize(
    ("events", "result", "first"),
    [
        (_report(_DEV), "routed", None),
        (_report(_DEV) + _report(_REVIEW) + _report(_TEST), "routed", None),
        (
            _report(_DEV)
            + _report(_TEST)
            + _event("execution.report", role=_REVIEW, status="completed"),
            "routed",
            None,
        ),
        (_report(_DEV) + _report(_TEST) + _report(_REVIEW), "verified", True),
        (_report(_TEST), "routed", None),
    ],
)
def test_routed_is_not_proof_of_delivery(
    tmp_path: Path, events: str, result: str, first: bool | None
) -> None:
    (tmp_path / "llm.jsonl").write_text(
        _event("request.started") + events + _finish(), encoding="utf-8"
    )
    (row,) = evaluate_history(tmp_path).requests
    assert row.outcome == result and row.first_pass is first
    assert row.tokens is None and row.build_id is None


def test_tools_across_roles_and_unconfirmed_results(tmp_path: Path) -> None:
    key = {"item_id": "item_1", "tool": "command_execution", "tool_name": "rg"}
    (tmp_path / "llm.jsonl").write_text(
        _event("request.started")
        + _event("tool.started", role=_TEST, **key)
        + _event("tool.started", role=_DEV, **key)
        + _event("tool.failed", role=_DEV, failure_reason="检索无匹配", **key)
        + _event("tool.failed", role=_DEV, failure_reason="检索无匹配", **key)
        + _event("tool.completed", role=_TEST, **key)
        + _event("tool.unconfirmed", role=_TEST, **key)
        + _event("tool.started", role=_DEV, **key)
        + _event("turn.completed", role=_DEV)
        + _event("tool.completed", role=_DEV, **key),
        encoding="utf-8",
    )
    (score,) = evaluate_history(tmp_path).requests
    (group,) = score.tools
    assert (group.success, group.failed, group.pending, group.repeated) == (2, 2, 2, 1)
    assert group.reasons == {"检索无匹配": 2}
    assert score.outcome == "unknown" and score.elapsed_ms is None


def test_refresh_is_idempotent_across_window_rotation_and_restarts(tmp_path: Path) -> None:
    archive = tmp_path / "llm.jsonl.2026-12-16"
    archive.write_text(
        _event("request.started") + _event("request.paused", status="clarify"), encoding="utf-8"
    )
    assert evaluate_history(tmp_path).requests[0].outcome == "waiting"
    active = tmp_path / "llm.jsonl"
    active.write_text(
        _event("request.resumed")
        + _event("intent.started") * 4001
        + _event(
            "request.finished",
            status="routed",
            intent="discussion",
            elapsed_ms=5,
            timestamp="2026-12-17T00:00:01+08:00",
        )
        + "invalid\n"
        + "x" * 70000
        + "\n"
        + _event("request.started", "next").rstrip(),
        encoding="utf-8",
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        for result in pool.map(evaluate_history, [tmp_path] * 2):
            assert len(result.requests) == 1
            assert (
                result.requests[0].elapsed_ms == 3000 and result.requests[0].roles[0].calls == 4001
            )
            assert result.skipped == 2
    archive.unlink()
    with active.open("a", encoding="utf-8") as stream:
        stream.write("\n")
    result = evaluate_history(tmp_path)
    assert (result.fragments, result.retained, len(result.requests)) == (1, 1, 2)
    with closing(sqlite3.connect(tmp_path / "evaluation.sqlite3")) as db:
        assert db.execute("SELECT COUNT(*) FROM measurements").fetchone() == (2,)


def test_evaluation_api_local_scope_and_corrupt_storage(tmp_path: Path) -> None:
    path = tmp_path / "llm.jsonl"
    path.write_text(_event("request.started") + _finish(), encoding="utf-8")
    with TestClient(create_app(tmp_path), base_url=_ORIGIN) as client:
        url = "/api/evaluation"
        assert client.get(url).status_code == 403
        assert (
            client.get(url, headers={**_HEADERS, "origin": "https://other.invalid"}).status_code
            == 403
        )
        assert client.get(url + "?x=1", headers=_HEADERS).status_code == 400
        assert client.post(url, headers=_HEADERS).status_code == 405
        assert not (tmp_path / "evaluation.sqlite3").exists()
        response = client.get(url, headers=_HEADERS)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert len(response.json()["requests"]) == 1 and "PRIVATE" not in response.text
        (tmp_path / "evaluation.sqlite3").write_bytes(b"PRIVATE")
        failed = client.get(url, headers=_HEADERS)
        assert failed.status_code == 503 and "PRIVATE" not in failed.text


def test_version_must_be_an_opaque_start_label() -> None:
    for row in (
        _event("request.started", build_id="PRIVATE"),
        _event("tool.started", build_id="a" * 16),
    ):
        with pytest.raises(ValueError):
            MonitorEvent.model_validate_json(row)


def test_offline_benchmark_keeps_failures_separate_from_requests(tmp_path: Path) -> None:
    results = benchmark._Results()
    for cases in benchmark._CASES.values():
        for case in cases:
            results.pytest_runtest_logreport(
                Mock(spec=pytest.TestReport, nodeid=f"test_{case}[a]", passed=True, when="call")
            )
    assert sum(group.passed for group in results.groups()) == 12
    # 一项参数分支失败时，其他分支通过也不能使该场景通过。
    case = next(iter(benchmark._CASES["返工与审查"]))
    results.pytest_runtest_logreport(
        Mock(spec=pytest.TestReport, nodeid=f"test_{case}[b]", passed=False, when="call")
    )
    save_benchmark(
        tmp_path,
        BenchmarkRun(
            suite="workflow-v1",
            build_id=None,
            started=datetime.now(UTC),
            elapsed_ms=123,
            groups=results.groups(),
        ),
    )
    data = evaluate_history(tmp_path)
    assert data.requests == []
    (run,) = data.benchmarks
    assert sum(group.passed for group in run.groups) == 11
