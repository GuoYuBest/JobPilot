"""离线三方报告只读归档，虚构诊断卷、共享调用与未确认计量。"""

import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from workbench.monitor.backend.gemma_reports import read_gemma_reports
from workbench.monitor.backend.monitor_api import create_app

_IDS = {
    "A": range(1, 31),
    "B": [*range(1, 18), *range(21, 29), *range(33, 38)],
    "C": range(1, 31),
    "D": [*range(1, 15), *range(19, 31)],
    "E": [*range(1, 9), *range(13, 31)],
    "F": [*range(1, 7), *range(9, 21)],
}


def _write_arm(path: Path, method: str, skip: bool) -> dict[str, Any]:
    rows = []
    groups = []

    def cost(size: int) -> dict[str, int]:
        calls = 0 if method == "static" else size
        return dict(
            calls=calls, failures=0, usage_reports=calls, known_tokens=calls * 10, elapsed_ms=size
        )

    for key, numbers in _IDS.items():
        n = len(numbers) - int(skip and key == "B")
        direct = method == "codex" and key in "ABD"
        kept = method == "static" and key == "C"
        for i, number in enumerate(numbers):
            case = f"{key}{number:02}"
            unknown = skip and case == "B27" and method == "codex"
            shared = key == "E" and number >= 13
            job = f"E{number - (number - 13) % 3:02}" if shared else case
            need = int(not (key == "A" and number >= 27 or key == "F" and number >= 17))
            need = {"B11": 2, "B12": 3}.get(case, need)
            row: dict[str, Any] = dict(
                method=method,
                id=case,
                job=job,
                required=need,
                passed=not kept,
                selected=4 if kept else need,
                hits=need,
                exact=not kept,
                outcome="not_filtered" if kept else "passed",
                note="private",
                **cost(int(job == case)),
            )
            if key in "ABDE":
                ranks = list(range(1, need + 1))
                row.update(final=ranks, initial=ranks)
            if key == "A" or (key == "B" and number <= 12) or (key == "D" and number <= 6):
                if direct:
                    row.update(initial=None)
                if need > 1:
                    row.update(ambiguous=1)
                if key == "D":
                    row.update(caller=1, test=1)
            elif key == "C":
                row.update(
                    retained=1,
                    filtered=not kept,
                    before_chars=2000,
                    saved_chars=0 if kept else 1000,
                )
            else:
                row.update(role=["planning", "development", "testing", "review"][i % 4])
                if key in "BDE":
                    row.update(lines=True)
                if key in "DE":
                    row.update(entered=True, related=True)
            if unknown:
                row.update(passed=None, outcome="unconfirmed", exact=None, selected=None, hits=None)
            rows.append(row)

        target = n + {"A": -4, "B": 3, "F": -4}.get(key, 0)
        totals = dict(precision=target, recall=target, exact=n, f1=2 * target)
        if key in "ABDE":
            totals["final5"] = target
            if not direct:
                totals["initial5"] = target
        if key in "AF":
            totals.update(empty=4)
        if key == "B":
            totals.update(ambiguous=2, lines=n - 12)
        if key == "C":
            totals.update(filtered=n, retained=n, chars=n * 2000)
        if key in "DE":
            links = n if key == "E" else n - 6
            totals.update(primary=n, entered=links, related=links, lines=links)
        if key == "D":
            totals.update(caller=6, test=6)
        if key == "E":
            totals.update(planning=7, development=7, testing=6, review=6)
        if key == "F":
            totals.update(supplement=target)
        metrics = {k: dict(hits=v, total=v) for k, v in totals.items()}
        if key == "C":
            metrics["chars"]["hits"] = 0 if kept else n * 1000
        if kept:
            metrics["exact"]["hits"] = metrics["filtered"]["hits"] = 0
            metrics["precision"]["total"] = 4 * n
            metrics["f1"]["total"] = 5 * n
        groups.append(
            dict(
                key=key,
                cases=n,
                attempted_items=len(numbers),
                passed=0 if kept else n,
                metrics=metrics,
                **cost(len(numbers) - (12 if key == "E" else 0)),
                **({"mrr": 1.0} if key in "ABDE" else {}),
            )
        )
    (path / f"{method}.jsonl").write_text("\n".join(map(json.dumps, reversed(rows))), "utf8")
    misses = 30 if method == "static" else 0
    passed = 160 - int(skip) - misses
    reasons = {"passed": passed}
    if misses:
        reasons["not_filtered"] = misses
    return dict(
        groups=groups,
        total=dict(cases=160 - int(skip), attempted_items=160, passed=passed, **cost(148)),
        reasons=reasons,
    )


def _record(base: Path, n: int, skip: bool = True) -> Path:
    path = base / f"compare-{n:032x}"
    path.mkdir(parents=True)
    data = dict(
        meta=dict(
            head="c" * 40,
            bank_sha256="b" * 64,
            snapshot="d" * 64,
            split="diagnostic",
            gemma="gemma4:12b",
            codex="gpt-5",
            effort="low",
            files={"private": "a" * 64},
        ),
        started="2026-05-01T00:00:00+00:00",
        finished=f"2026-05-01T00:00:{n:02}+00:00",
        grading_items=160 - int(skip),
        usage_items=160,
        excluded=["B27"] if skip else [],
        exclusion_note="private",
        methods={m: _write_arm(path, m, skip) for m in ("static", "gemma", "codex")},
    )
    (path / "report.json").write_text(json.dumps(data), "utf8")
    return path


def test_compare_rounds_use_distinct_denominators_and_only_public_fields(tmp_path: Path) -> None:
    reports = tmp_path / "output" / "tests"
    latest = _record(reports, 2)
    original = _record(reports, 1, False)
    with TestClient(
        create_app(tmp_path),
        base_url="http://127.0.0.1:8765",
        headers={"Sec-Fetch-Site": "same-origin"},
    ) as client:
        response = client.get("/api/gemma")
        assert response.status_code == 200 and "private" not in response.text
        offline = response.json()["offline"]
        assert offline["skipped"] == 0 and not offline["assist"]
        first, second = offline["compare"]
        assert [first["id"], second["id"]] == [latest.name, original.name]
        assert first["excluded"] == ["B27"] and not second["excluded"]
        assert first["details"][53] == dict(
            id="B27", role="review", static="passed", gemma="passed", codex="unconfirmed"
        )
        for groups in first["methods"].values():
            assert sum(g["cases"] for g in groups) == 159
            assert sum(g["attempted_items"] for g in groups) == 160
        b = first["methods"]["codex"][1]
        assert b["known_tokens"] == 300 and b["cases"] == 29 and "initial5" not in b["metrics"]
        assert first["methods"]["static"][2]["metrics"]["precision"] == dict(hits=30, total=120)
        assert first["methods"]["gemma"][4]["calls"] == 14
        assert "mrr" not in first["methods"]["gemma"][5]


def test_compare_skips_bad_rounds_without_losing_other_reports(tmp_path: Path) -> None:
    good = _record(tmp_path, 1)
    for i in range(2, 11):
        path = _record(tmp_path, i)
        log = path / "gemma.jsonl"
        lines = log.read_text("utf8").splitlines()
        if i == 2:
            log.unlink()
        elif i == 3:
            log.write_text("\n".join(lines[:-1] + [lines[0]]), "utf8")
        elif i == 4:
            log.write_text(
                log.read_text("utf8").replace('{"method":', '{"method":"gemma","method":', 1),
                "utf8",
            )
        elif i == 5:
            log.write_bytes(b"X" * (2**20 + 1))
        elif i == 6:
            log.write_text(
                log.read_text("utf8").replace('"known_tokens": 10', '"known_tokens": 1', 1), "utf8"
            )
        else:
            report = path / "report.json"
            data = json.loads(report.read_text("utf8"))
            if i == 7:
                data["excluded"] = ["B28"]
            if i == 8:
                data["methods"]["codex"]["groups"][4]["metrics"]["related"]["hits"] -= 1
            if i == 9:
                data["meta"]["codex"] = "private"
            if i == 10:
                data["methods"]["static"]["total"]["passed"] -= 1
            report.write_text(json.dumps(data), "utf8")
    result = read_gemma_reports(tmp_path)
    assert result.skipped == 9 and [r.id for r in result.compare] == [good.name]
