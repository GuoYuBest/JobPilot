"""验证本地 LangSmith 执行、离线隔离、结果完整性与历史兼容性。"""

import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient
from langsmith import Client
from langsmith.schemas import Example

from workbench.evaluation import benchmark
from workbench.evaluation.evaluation_store import (
    CaseScore,
    LangSmithRun,
    WorkflowSample,
    save_langsmith_run,
)
from workbench.evaluation.langsmith_eval import evaluate_cases
from workbench.monitor.backend.monitor_api import create_app


def _sample(**fields: object) -> WorkflowSample:
    return WorkflowSample.model_validate(
        {
            "group": "中断与恢复",
            "name": "重新确认",
            "expected": [["clarify", "routed"]],
            "observed": [["clarify", "routed"]],
            "assertions": True,
            **fields,
        }
    )


def test_local_sdk_compares_real_states_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "true")
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "https://fixture.invalid")
    monkeypatch.setenv("LANGSMITH_API_KEY", "fixture")
    samples = [
        _sample(),
        _sample(name="少一次暂停", observed=[["routed"]]),
        _sample(name="断言失败", assertions=False),
        _sample(name="缺少分支", expected=[["clarify", "routed"], ["error"]]),
        _sample(name="多余分支", observed=[["clarify", "routed"], ["error"]]),
    ]
    with (
        patch("requests.Session.send", side_effect=AssertionError("HTTP")) as send,
        patch.object(socket.socket, "connect", side_effect=AssertionError("TCP")) as connect,
        patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS")) as resolve,
    ):
        rows = evaluate_cases("workflow-v1", samples)
        send.assert_not_called()
        connect.assert_not_called()
        resolve.assert_not_called()
    assert [(r.assertions, r.matched) for r in rows] == [
        (True, True),
        (True, False),
        (False, True),
        (True, False),
        (True, False),
    ]


@pytest.mark.parametrize(
    "error", ["absent", "repeat", "missing_score", "target_error", "bad_score"]
)
def test_incomplete_sdk_results_do_not_create_success(
    error: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def incomplete(*args: object, data: list[Example], **kwargs: object) -> list[object]:
        assert kwargs["upload_runs"] is False and kwargs["disable_evaluator_tracing"] is True
        assert data[0].inputs == {"case": "重新确认"}
        scores = [Mock(key="assertions", score=1)]
        if error != "missing_score":
            scores.append(Mock(key="matched", score=0.5 if error == "bad_score" else 1))
        result = {
            "example": data[0],
            "run": Mock(error="PRIVATE" if error == "target_error" else None),
            "evaluation_results": {"results": scores},
        }
        return [] if error == "absent" else [result] * (2 if error == "repeat" else 1)

    monkeypatch.setattr(Client, "evaluate", incomplete)
    with pytest.raises(ValueError, match="本地评测"):
        evaluate_cases("workflow-v1", [_sample()])
    assert not (tmp_path / "evaluation.sqlite3").exists()


def test_legacy_workflow_benchmark_cannot_be_started(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    runner = Mock(side_effect=AssertionError("不应启动旧工作流"))
    monkeypatch.setattr(pytest, "main", runner)
    with pytest.raises(SystemExit) as error:
        benchmark.main(["--langsmith"])
    assert error.value.code == 2
    runner.assert_not_called()
    assert not list(tmp_path.iterdir())


def test_experiments_are_read_only_and_persist_across_refresh(tmp_path: Path) -> None:
    case = CaseScore(**_sample().model_dump(), matched=True)
    started = datetime.now(UTC)
    for index in range(13):
        run = LangSmithRun(
            suite="workflow-v1",
            build_id=None,
            elapsed_ms=2,
            sdk_version="0.16.12",
            started=started + timedelta(seconds=index),
            cases=[case],
        )
        save_langsmith_run(tmp_path, run)
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1:8765") as client:
        headers = {"sec-fetch-site": "same-origin"}
        response = client.get("/api/evaluation", headers=headers)
        records = response.json()["langsmith_runs"]
        assert len(records) == 12 and records[0] == run.model_dump(mode="json")
        assert client.get("/api/evaluation", headers=headers).json()["langsmith_runs"] == records
        assert client.post("/api/evaluation", headers=headers).status_code == 405
        assert "PRIVATE" not in response.text
    with pytest.raises(ValueError):
        _sample(observed=[["PRIVATE"]])
    with pytest.raises(ValueError):
        _sample(prompt="PRIVATE")
    with pytest.raises(ValueError):
        CaseScore(**_sample().model_dump(), matched=False)
    with pytest.raises(ValueError):
        LangSmithRun.model_validate({**run.model_dump(), "cases": [case, case]})


def test_fixture_captures_only_allowed_states_and_blocks_skips(tmp_path: Path) -> None:
    results = benchmark._Results(collect_states=True)
    case = next(iter(benchmark._CASES["需求与授权"]))
    item = Mock(spec=pytest.Function, funcargs={"cli": Mock(), "tmp_path": tmp_path})
    item.name = f"test_{case}[PRIVATE]"
    (tmp_path / "llm.jsonl").write_text(
        '{"request_id":"fake","event":"request.finished","level":"INFO",'
        '"timestamp":"2026-12-17T01:00:00Z","status":"PRIVATE"}\n',
        encoding="utf-8",
    )
    results.pytest_runtest_teardown(item)
    for success in [True, False]:
        results.pytest_runtest_logreport(
            Mock(spec=pytest.TestReport, nodeid=item.name, passed=success, when="call")
        )
    samples = results.samples()
    assert len(samples) == 12 and sum(len(row.expected) for row in samples) == 17
    assert samples[0].observed == [["unknown"]] and not samples[0].assertions
    assert "PRIVATE" not in samples[0].model_dump_json()
