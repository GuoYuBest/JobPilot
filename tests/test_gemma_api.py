"""从真实日志写入到监测接口的 Gemma 检索统计。只使用临时文件和虚构响应。"""

import json
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.config import DevelopmentLogSettings, GemmaStages, ModelPreferences
from workbench.evaluation.evidence_report import case_ids
from workbench.logger import configure_llm_logging, request_context, shutdown_llm_logging
from workbench.logger.retrieval_metrics import measure_retrieval, record_skip
from workbench.models import query_features
from workbench.models.gemma import GemmaSession
from workbench.monitor.backend.gemma_api import read_runtime
from workbench.monitor.backend.monitor_api import create_app

_HEADERS = {"Sec-Fetch-Site": "same-origin"}
_URL = "http://127.0.0.1:8765"


def _line(event: str, request: str = "a", **values: object) -> str:
    return (
        json.dumps(
            dict(
                timestamp="2026-12-19T12:00:00+08:00",
                request_id=request,
                level="INFO",
                event=event,
                message="sensitive-prompt",
                **values,
            )
        )
        + "\n"
    )


def test_dashboard_only_reports_codex_retrieval_stages(tmp_path: Path) -> None:
    with (
        patch("workbench.monitor.backend.gemma_api.read_model_preferences") as read,
        TestClient(create_app(tmp_path), base_url=_URL, headers=_HEADERS) as client,
    ):
        for stage in "abcdefghi":
            prefs = ModelPreferences(
                agent_provider="codex",
                assistant_model="gemma4:12b",
                gemma_model=None,
                gemma_stages=GemmaStages.all_disabled().model_copy(update={stage: True}),
                retrieval_override=None,
                summary_override=None,
                revision="a" * 64,
            )
            read.return_value = prefs
            assert client.get("/api/gemma").json()["enabled"] == (stage in "abcdef")
        read.return_value = prefs.model_copy(
            update={"agent_provider": "gemma", "gemma_stages": GemmaStages.all_enabled()}
        )
        assert client.get("/api/gemma").json()["enabled"] is False


def test_gemma_attempts_preserve_existing_usage_and_hide_content(tmp_path: Path) -> None:
    def invoke(*args: object) -> str:
        record = args[-1]
        if callable(record):
            record(17)
        return '["orders"]' if "keywords" in str(args[1]) else "[1]"

    configure_llm_logging(DevelopmentLogSettings(directory=tmp_path))
    try:
        with (
            request_context("sample"),
            patch.object(query_features, "_invoke_gemma", side_effect=invoke),
        ):
            session = GemmaSession()
            record_skip("file_route")
            with measure_retrieval():
                record_skip("search_gap")
                record_skip("search_gap")
                record_skip("index_few")
                assert session.keywords("private-keywords") == ("orders",)
                assert session.select("private-task", ["one", "two"]) == (1,)
                assert session.tokens == 34 and session.usage_reports == 2
                assert query_features.select_candidates(
                    "private-task", ["one", "two"], for_search=True
                ) == (1,)
                with patch.object(query_features, "_invoke_gemma", side_effect=TimeoutError):
                    try:
                        session.select("private-task", ["one"])
                    except RuntimeError:
                        pass
                    else:
                        raise AssertionError("必须保留失败语义")
            session.select("private-task", ["one"])
    finally:
        shutdown_llm_logging()
    raw = (tmp_path / "llm.jsonl").read_text("utf8")
    assert "private" not in raw and "orders" not in raw and "TimeoutError" not in raw
    result = read_runtime(tmp_path)
    assert result.skips == {"search_gap": 2, "index_few": 1}
    assert result.participated == result.requests == 1
    assert [s.calls for s in result.stages] == [1, 2, 1]
    assert [s.failures for s in result.stages] == [0, 1, 0]
    assert all(s.known_tokens == 17 and s.usage_reports == 1 for s in result.stages)
    assert result.recent[0].tokens is None and result.recent[0].message.endswith("失败")


def test_gemma_runtime_counts_only_paired_results_across_rotation(tmp_path: Path) -> None:
    (tmp_path / "llm.jsonl.2026-12-18").write_text(
        _line("retrieval.code_selected", "legacy")
        + _line("retrieval.static", "legacy")
        + _line("gemma.requested", "manual")
        + _line("retrieval.enabled") * 2
        + _line("retrieval.enabled", "idle")
        + _line("retrieval.search_selected"),
        encoding="utf8",
    )
    delivery = _line("retrieval.delivered", before_tokens=840, after_tokens=300)
    reread = _line("retrieval.reread", after_tokens=824)
    (tmp_path / "llm.jsonl").write_text(
        "broken\n"
        + _line("retrieval.reread", "wrong", after_tokens=900)
        + _line("retrieval.delivered", "wrong", before_tokens=880, after_tokens=50)
        + reread
        + delivery * 2
        + reread * 2
        + _line("retrieval.search_kept")
        + _line("retrieval.search_unavailable")
        + _line("retrieval.search_failed")
        + _line("retrieval.locate", "orphan", elapsed_ms=1000, status="completed")
        + "".join(
            _line("retrieval.locate", status="completed", elapsed_ms=i, gemma_tokens=0)
            for i in range(1, 41)
        ),
        encoding="utf8",
    )
    with TestClient(create_app(tmp_path), base_url=_URL, headers=_HEADERS) as client:
        response = client.get("/api/gemma")
        assert response.status_code == 200 and "sensitive" not in response.text
        assert response.json()["offline"]["unavailable"]
        data = response.json()["runtime"]
        assert data == client.get("/api/gemma").json()["runtime"]
        assert data["skipped"] == 1
        assert data["requests"] == 2 and data["participated"] == 1
        assert data["legacy_selected"] == data["static_events"] == data["gemma_requests"] == 1
        assert data["stages"][0]["mean_ms"] is None
        stage = data["stages"][1]
        assert stage["calls"] == stage["usage_reports"] == 40 and stage["known_tokens"] == 0
        assert stage["mean_ms"] == 20.5 and stage["p95_ms"] == 38
        assert len(data["recent"]) == 30 and data["recent"][0]["elapsed_ms"] == 40
        assert data["selected"] == data["kept"] == data["failed"] == data["unavailable"] == 1
        assert data["measured"] == data["rereads"] == 1
        assert (data["before_tokens"], data["after_tokens"], data["reread_tokens"]) == (
            840,
            300,
            824,
        )


def test_gemma_unsafe_totals_skip_only_affected_events(tmp_path: Path) -> None:
    limit = 2**53 - 1
    (tmp_path / "llm.jsonl").write_text(
        _line("retrieval.enabled")
        + _line("retrieval.filter", status="completed", elapsed_ms=5, gemma_tokens=1)
        + _line("retrieval.filter", status="completed", elapsed_ms=5, gemma_tokens=limit)
        + _line("retrieval.locate", status="completed", elapsed_ms=5, gemma_tokens=limit)
        + _line("retrieval.search_selected")
        + _line("retrieval.delivered", before_tokens=8, after_tokens=4)
        + _line("retrieval.reread", after_tokens=8)
        + _line("retrieval.search_selected", "b")
        + _line("retrieval.delivered", "b", before_tokens=limit, after_tokens=4)
        + _line("retrieval.search_selected", "c")
        + _line("retrieval.delivered", "c", before_tokens=10, after_tokens=2)
        + _line("retrieval.reread", "c", after_tokens=limit)
        + _line("retrieval.keywords", status="completed", elapsed_ms=5, gemma_tokens=2),
        encoding="utf8",
    )
    result = read_runtime(tmp_path)
    assert result.skipped == 4
    assert [s.known_tokens for s in result.stages] == [2, 0, 1]
    assert result.measured == 2 and result.rereads == 1
    assert (result.before_tokens, result.after_tokens, result.reread_tokens) == (18, 6, 8)


def test_gemma_access_and_missing_or_unavailable_data(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path), base_url=_URL) as client:
        assert client.get("/api/gemma").status_code == 403
        assert client.get("/api/gemma", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
        assert client.get("/api/gemma?path=other", headers=_HEADERS).status_code == 400
        assert (
            client.post("/api/gemma", headers={**_HEADERS, "origin": _URL}, json={}).status_code
            == 405
        )
        empty = client.get("/api/gemma", headers=_HEADERS).json()
        assert empty["offline"]["evidence"] == []
        assert empty["runtime"]["requests"] == 0 and not empty["runtime"]["recent"]
        assert all(s["p95_ms"] is None for s in empty["runtime"]["stages"])
        with patch(
            "workbench.monitor.backend.gemma_api.iter_history", side_effect=OSError("private")
        ):
            error = client.get("/api/gemma", headers=_HEADERS)
            assert error.status_code == 503 and "private" not in error.text


def test_evidence_only_dashboard_keeps_usage_and_skips_unsafe_round(tmp_path: Path) -> None:
    reports = tmp_path / "output" / "tests"
    folder = reports / ("evidence-" + "a" * 32)
    folder.mkdir(parents=True)
    data = dict(
        id=folder.name,
        timestamp="2026-12-20T00:00:00+00:00",
        model="gemma4:12b",
        head="a" * 40,
        dirty=False,
        bank_sha256="b" * 64,
        snapshot="c" * 64,
        split="diagnostic",
        rows=[
            dict(
                id=key,
                role="testing",
                stage="handoff" if key.startswith("E") else "excerpt",
                outcome="passed",
                calls=1 if key.startswith("E") else 2,
                known_tokens=0,
                usage_reports=int(key != "A01"),
                elapsed_ms=10.5,
            )
            for key in case_ids("diagnostic")
        ],
    )
    body = json.dumps(data)
    (folder / "report.json").write_text(body, encoding="utf8")
    for name in ("b", "c"):
        bad = reports / ("evidence-" + name * 32)
        bad.mkdir()
        content = body if name == "b" else json.dumps({**data, "id": bad.name, "prompt": "private"})
        (bad / "report.json").write_text(content, encoding="utf8")
    with TestClient(create_app(tmp_path), base_url=_URL, headers=_HEADERS) as client:
        response = client.get("/api/gemma")
        assert response.status_code == 200 and "private" not in response.text
        offline = response.json()["offline"]
        assert offline["skipped"] == 2 and not offline["retrieval"]
        assert offline["evidence"] == [data]

        # 同一接口读取新旧报告，不能给旧档补入名次或用新档填充。
        ranked = json.loads(body)
        ranked["id"] = "evidence-" + "d" * 32
        ranked["timestamp"] = "2026-12-21T00:00:00+00:00"
        for row in ranked["rows"]:
            if row["stage"] != "handoff":
                row["ranking"] = dict(pool_size=8, initial_rank=1, selected=1, hit_rank=1)
        ranked["rows"][0].update(
            stage="primary",
            outcome="wrong_primary",
            calls=1,
            ranking=dict(pool_size=8, initial_rank=6, selected=2, hit_rank=2),
        )
        directory = reports / ranked["id"]
        directory.mkdir()
        path = directory / "report.json"
        path.write_text(json.dumps(ranked), encoding="utf8")
        assert client.get("/api/gemma").json()["offline"]["evidence"] == [ranked, data]
        del ranked["rows"][1]["ranking"]
        path.write_text(json.dumps(ranked), encoding="utf8")
        offline = client.get("/api/gemma").json()["offline"]
        assert offline["skipped"] == 3 and offline["evidence"] == [data]
        assert (folder / "report.json").read_text(encoding="utf8") == body


def _assist_fixture(diagnostic: bool) -> dict[str, object]:
    """虚构全通过样本，零分母表示该卷没有这种题。"""

    def group(key: str, size: int, **totals: int) -> dict[str, object]:
        if key in "DE":
            totals.update(
                precision=size, recall=size, f1=2 * size, exact=size, initial5=size, final5=size
            )
        metrics = {k: dict(hits=n, total=n) for k, n in totals.items()}
        if key == "C":
            metrics["chars"]["hits"] = 35000
        return dict(
            key=key,
            cases=size,
            passed=size,
            calls=size,
            failures=0,
            known_tokens=10 * size,
            usage_reports=size,
            elapsed_ms=12.5 * size,
            metrics=metrics,
            **({"mrr": 1.0} if key in "ABDE" else {}),
        )

    b, direct, links, extra = (30, 6, 20, 3) if diagnostic else (10, 0, 4, 0)
    size = direct + links
    groups = [
        group(
            "B",
            b,
            precision=b + extra,
            recall=b + extra,
            f1=2 * (b + extra),
            exact=b,
            initial5=b + extra,
            final5=b + extra,
            ambiguous=2 if diagnostic else 0,
            lines=b - 12 if diagnostic else b,
        ),
        group(
            "D",
            size,
            primary=size,
            caller=direct,
            test=direct,
            entered=links,
            related=links,
            lines=links,
        ),
        group(
            "E",
            size,
            primary=size,
            entered=size,
            related=size,
            lines=size,
            planning=7 if diagnostic else 1,
            development=7 if diagnostic else 1,
            testing=6 if diagnostic else 1,
            review=6 if diagnostic else 1,
        ),
        group(
            "F",
            18 if diagnostic else 2,
            exact=18 if diagnostic else 2,
            supplement=14 if diagnostic else 2,
            empty=4 if diagnostic else 0,
        ),
    ]
    if diagnostic:
        groups.insert(
            0,
            group(
                "A", 30, precision=26, recall=26, f1=52, exact=30, empty=4, initial5=26, final5=26
            ),
        )
        groups.insert(
            2,
            group(
                "C",
                30,
                precision=43,
                recall=43,
                f1=86,
                exact=30,
                filtered=30,
                retained=43,
                chars=100000,
            ),
        )
    return dict(
        id="assist-" + ("a" if diagnostic else "b") * 32,
        timestamp=f"2026-12-{20 if diagnostic else 21}T00:00:00+00:00",
        model="gemma4:12b",
        head="a" * 40,
        bank_sha256="b" * 64,
        snapshot="c" * 64,
        split="diagnostic" if diagnostic else "holdout",
        groups=groups,
    )


def _invalid_assists(regular: dict[str, object]) -> list[str]:
    invalid = [json.dumps(regular), "{", '{"id":1,"id":2}']
    for group, changes in (
        (0, {"mrr": None}),
        (0, {"known_tokens": 2**53 - 1}),
        (1, {"usage_reports": 100}),
        (2, {"prompt": "private"}),
        (2, {"mrr": 0.5}),
        (3, {"key": "E"}),
        (4, {"elapsed_ms": -0.5}),
        (5, {"passed": True}),
    ):
        data = json.loads(json.dumps(regular))
        data["id"] = f"assist-{len(invalid):032x}"
        data["groups"][group].update(changes)
        invalid.append(json.dumps(data))
    for group, metric in enumerate(("initial5", "f1", "retained", "lines", "review", "empty")):
        data = json.loads(json.dumps(regular))
        data["id"] = f"assist-{len(invalid):032x}"
        data["groups"][group]["metrics"][metric] = {"hits": 0, "total": 0}
        invalid.append(json.dumps(data))
    for group, metric in ((3, "exact"), (4, "final5"), (5, "exact")):
        data = json.loads(json.dumps(regular))
        data["id"] = f"assist-{len(invalid):032x}"
        data["groups"][group]["metrics"][metric]["hits"] -= 1
        invalid.append(json.dumps(data))
    return invalid


def test_assist_archives_are_isolated_and_ordered_by_timestamp(tmp_path: Path) -> None:
    reports = tmp_path / "output" / "tests"
    regular, held = _assist_fixture(True), _assist_fixture(False)
    for report in (held, regular):
        folder = reports / str(report["id"])
        folder.mkdir(parents=True)
        (folder / "report.json").write_text(json.dumps(report), "utf8")
    pending = reports / ("pending-" + str(regular["id"]))
    pending.mkdir()
    (pending / "report.json").write_text("private", "utf8")
    with TestClient(create_app(tmp_path), base_url=_URL, headers=_HEADERS) as client:
        offline = client.get("/api/gemma").json()["offline"]
        assert offline["assist"] == [held, regular] and offline["skipped"] == 0
        assert not offline["evidence"] and not offline["retrieval"]
        invalid_reports = _invalid_assists(regular)
        for index, invalid in enumerate(invalid_reports):
            folder = reports / f"assist-{index:032x}"
            folder.mkdir()
            (folder / "report.json").write_text(invalid, "utf8")
        response = client.get("/api/gemma")
        assert response.status_code == 200 and "private" not in response.text
        offline = response.json()["offline"]
        assert offline["assist"] == [held, regular] and offline["skipped"] == len(invalid_reports)
