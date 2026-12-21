"""用虚构的本机定位回放验证配对、历史隔离和同源接口。"""

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from test_candidate_api import _HEADERS, _ORIGIN

from workbench.monitor.backend import monitor_api, rag_comparison
from workbench.monitor.backend.rag_comparison import COMPARISON_PATH, read_rag_comparison

_OLD = "gemma-rag-20260101-100000"
_NEW = "gemma-rag-20260102-100000"
_KEY = "a1234567"
_MODEL = "gemma4:12b-qlora-v3"


def _archive(*, legacy: bool = False) -> dict[str, Any]:
    def step(tag: str, digit: str, picks: list[int], ref: str | None = None) -> dict[str, Any]:
        return dict(
            test=_KEY + "-" + tag,
            ref=ref,
            model=_MODEL,
            http=200,
            matched_capture=True,
            picks=picks,
            elapsed_ms=123,
            tokens=None if digit == "1" else 25,
            pair_hash=digit * 64,
        )

    checks: dict[str, Any] = dict(
        removed=True,
        excludes_same_request=True,
        unrelated_excluded=True,
        distant_paraphrase_excluded=True,
    )
    steps = [step("pending-1", "1", [2]), step("pending-2", "2", [])]
    case: dict[str, Any] = dict(
        source="b" * 10,
        target=[1, 2],
        ref="R1",
        steps=steps,
        checks=checks,
        temp_removed=True,
        private="secret text",
    )
    if not legacy:
        steps.append(step("pending-3", "3", [3]))
        checks["no_enhancement_negatives"] = [True] * 6
        case.update(
            reverse_target=[8, 7],
            reverse=[step("reverse-base", "4", [8]), step("reverse-cue", "4", [7, 8], "R1")],
        )
    steps.extend(
        [
            step("approved-1", "1", [1] if legacy else [2, 1], "R1"),
            step("approved-2", "2", [1, 2, 3], "R1"),
        ]
    )
    if not legacy:
        steps.append(step("approved-3", "3", [], "R1"))
    steps.append(step("revoked-1", "1", [2]))
    return dict(
        version="a" * 7 if legacy else "a" * 7 + "+working-tree",
        local_model=_MODEL,
        model_digest_prefix="c" * 12,
        scope=rag_comparison._SCOPE,
        cases={_KEY: case},
    )


def _save(folder: Path, data: dict[str, Any], name: str = "delivery.json") -> Path:
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.write_text(json.dumps(data), encoding="utf8")
    return path


def test_summary_and_separate_cohorts(tmp_path: Path) -> None:
    _save(tmp_path / _OLD, _archive(legacy=True), "observations.json")
    _save(tmp_path / _NEW, _archive())
    _save(tmp_path / _NEW, {}, "observations.json")
    report = read_rag_comparison(tmp_path)
    assert not report.skipped and not report.limited
    current, previous = report.runs
    assert current.id == _NEW and previous.id == _OLD
    primary, rewrite, reverse = current.groups
    [old] = previous.groups
    assert primary.cohort == old.cohort and old.assisted.exact == 0
    assert primary.baseline.hits == 1 and primary.baseline.delivered == 0
    assert primary.assisted.model_dump() == dict(
        cases=2,
        hits=4,
        required=4,
        selected=5,
        exact=1,
        delivered=2,
        mean_ms=123.0,
        known_tokens=25,
        unknown_usage=1,
    )
    assert rewrite.kind == "rewrite" and rewrite.assisted.selected == 0
    assert reverse.kind == "reverse" and reverse.assisted.exact == 1
    for field in ("secret text", _KEY, "1" * 64, "private", "pair_hash", "picks", "source"):
        assert field not in report.model_dump_json()


@pytest.mark.parametrize("change", ["source", "digest", "baseline", "target", "hash"])
def test_mismatched_history_has_different_cohort(tmp_path: Path, change: str) -> None:
    _save(tmp_path / _NEW, _archive())
    data = _archive(legacy=True)
    case = data["cases"][_KEY]
    if change == "source":
        case["source"] = "e" * 10
    elif change == "digest":
        data["model_digest_prefix"] = "e" * 12
    elif change == "baseline":
        case["steps"][0]["picks"] = []
    elif change == "target":
        case["target"] = [1, 3]
    else:
        for i in (0, 2, 4):
            case["steps"][i]["pair_hash"] = "e" * 64
    _save(tmp_path / _OLD, data, "observations.json")
    first, second = read_rag_comparison(tmp_path).runs
    assert first.groups[0].cohort != second.groups[0].cohort


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("model", "gemma4:4b"),
        ("ref", None),
        ("test", _KEY + "-approved-2"),
        ("picks", [1, 1]),
        ("picks", [True]),
        ("picks", [9]),
        ("matched_capture", False),
        ("http", 503),
        ("pair_hash", "f" * 64),
        ("tokens", -1),
        ("elapsed_ms", float("inf")),
    ],
)
def test_bad_step_drops_whole_run(tmp_path: Path, field: str, bad: object) -> None:
    data = _archive()
    data["cases"][_KEY]["steps"][3][field] = bad
    _save(tmp_path / _NEW, data)
    _save(tmp_path / _OLD, _archive(legacy=True), "observations.json")
    report = read_rag_comparison(tmp_path)
    assert [r.id for r in report.runs] == [_OLD] and report.skipped == 1


@pytest.mark.parametrize("defect", ["alias", "duplicate", "reverse", "checks", "scope"])
def test_invalid_evidence_is_not_comparable(tmp_path: Path, defect: str) -> None:
    data = _archive()
    case = data["cases"][_KEY]
    if defect == "alias":
        data["local_model"] = "gemma4-qlora-v3"
        for step in case["steps"] + case["reverse"]:
            step["model"] = data["local_model"]
    elif defect == "duplicate":
        for step in case["reverse"]:
            step["pair_hash"] = case["steps"][0]["pair_hash"]
    elif defect == "reverse":
        case["reverse_target"] = case["target"]
    elif defect == "checks":
        case["checks"]["removed"] = False
    else:
        data["scope"] = "demo"
    _save(tmp_path / _NEW, data)
    assert read_rag_comparison(tmp_path).skipped == 1


@pytest.mark.parametrize("slot", ["approved", "revoked", "target"])
def test_eight_cards_allow_only_three_picks(tmp_path: Path, slot: str) -> None:
    data = _archive()
    case = data["cases"][_KEY]
    if slot == "target":
        case.update(target=[1, 2, 3, 4], reverse_target=[8, 7, 6, 5])
    else:
        case["steps"][3 if slot == "approved" else -1]["picks"] = [1, 2, 3, 4]
    _save(tmp_path / _NEW, data)
    assert read_rag_comparison(tmp_path).skipped == 1


def test_no_fallback_to_drafts_or_redirects(tmp_path: Path) -> None:
    assert not read_rag_comparison(tmp_path / "absent").runs
    folder = tmp_path / _NEW
    draft = _archive()
    draft["cases"][_KEY].pop("reverse")
    _save(folder, draft, "observations.json")
    assert read_rag_comparison(tmp_path).skipped == 1
    _save(folder, _archive(legacy=True), "observations.json")
    path = _save(folder, _archive())
    text = path.read_text("utf8")
    path.write_text('{"version":"abcdef0",' + text[1:], encoding="utf8")
    assert read_rag_comparison(tmp_path).skipped == 1
    path.write_text(text, encoding="utf8")
    (folder / "other.json").hardlink_to(path)
    assert read_rag_comparison(tmp_path).skipped == 1
    with patch.object(rag_comparison, "_MAX_ENTRIES", 0):
        assert read_rag_comparison(tmp_path).limited


def test_route_is_same_origin_and_isolated(tmp_path: Path) -> None:
    with patch.object(monitor_api, "get_llm_log_directory", return_value=tmp_path):
        app = monitor_api.create_app()
    with (
        TestClient(app, base_url=_ORIGIN) as client,
        patch.object(monitor_api, "read_rag_comparison") as read,
    ):
        assert client.get(COMPARISON_PATH).status_code == 403
        client.headers.update(_HEADERS)
        assert client.get(COMPARISON_PATH + "?file=private").status_code == 400
        assert client.post(COMPARISON_PATH, json={}).status_code == 405
        assert (
            client.get(COMPARISON_PATH, headers={"Origin": "https://example.org"}).status_code
            == 403
        )
        with TestClient(
            monitor_api.create_app(tmp_path), base_url=_ORIGIN, headers=_HEADERS
        ) as isolated:
            assert isolated.get(COMPARISON_PATH).status_code == 503
        read.assert_not_called()
        _save(tmp_path / _NEW, _archive())
        read.return_value = read_rag_comparison(tmp_path)
        response = client.get(COMPARISON_PATH)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert response.json() == read.return_value.model_dump()
        read.side_effect = OSError("private")
        failure = client.get(COMPARISON_PATH)
        assert failure.status_code == 503 and "private" not in failure.text
