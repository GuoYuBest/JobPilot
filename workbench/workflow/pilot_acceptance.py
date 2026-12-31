"""逐项绑定检查及同树证据。"""

import hashlib
import json
import sqlite3
from collections.abc import Sequence
from typing import TYPE_CHECKING

from .pilot_scenarios import _read_plan, check_assertions, check_scenarios, scenario_rows
from .task_store import TaskConflictError, table_exists

if TYPE_CHECKING:
    from .pilot_review import PilotReviewRun
    from .pilot_test_checks import PilotApprovedCheck
    from .pilot_tester import PilotTesterRun


class AcceptanceCoverageError(ValueError):
    """验收关联无效。"""


def _key(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _has_anchor(db: sqlite3.Connection) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM pragma_table_info('pilot_developer_runs') WHERE name='acceptance_digest'"
        ).fetchone()
        is not None
    )


def _digest(db: sqlite3.Connection, task_id: str, keys: str, bindings: str | None) -> str:
    from .pilot_test_checks import _stored_check_manifest

    manifest = None
    if bindings is not None:
        row = _stored_check_manifest(db, task_id)
        if row is None:
            raise TaskConflictError("缺少已关联的批准检查清单")
        manifest = row[0].hex()
    return _key(json.dumps([task_id, keys, bindings, manifest]))


def _seal(db: sqlite3.Connection, task_id: str) -> None:
    keys, bindings = db.execute(
        "SELECT criteria,bindings FROM pilot_acceptance WHERE task_id=?", (task_id,)
    ).fetchone()
    db.execute(
        "UPDATE pilot_developer_runs SET acceptance_digest=? WHERE task_id=?",
        (_digest(db, task_id, keys, bindings), task_id),
    )


def save_acceptance(db: sqlite3.Connection, task_id: str, acceptance: tuple[str, ...]) -> None:
    """仅保存有序摘要。"""
    if not acceptance or len(set(acceptance)) != len(acceptance):
        raise AcceptanceCoverageError("验收项缺失或重复")
    if not _has_anchor(db):
        db.execute("ALTER TABLE pilot_developer_runs ADD COLUMN acceptance_digest TEXT")
    db.execute("""CREATE TABLE IF NOT EXISTS pilot_acceptance (
        task_id TEXT PRIMARY KEY REFERENCES pilot_developer_runs(task_id),
        criteria TEXT NOT NULL, bindings TEXT, review_call_id TEXT
    ) STRICT""")
    keys = json.dumps([_key(item) for item in acceptance])
    if db.execute(
        "SELECT acceptance_digest FROM pilot_developer_runs WHERE task_id=?", (task_id,)
    ).fetchone() == (None,):
        db.execute(
            "INSERT OR IGNORE INTO pilot_acceptance(task_id,criteria) VALUES (?,?)", (task_id, keys)
        )
        _seal(db, task_id)
    if _criteria(db, task_id)[0] != json.loads(keys):
        raise TaskConflictError("验收依据与原任务不一致")


def _criteria(db: sqlite3.Connection, task_id: str) -> tuple[list[str], str | None]:
    anchor = (
        db.execute(
            "SELECT acceptance_digest FROM pilot_developer_runs WHERE task_id=?", (task_id,)
        ).fetchone()
        if _has_anchor(db)
        else None
    )
    if table_exists(db, "pilot_acceptance"):
        row = db.execute(
            "SELECT criteria,bindings FROM pilot_acceptance WHERE task_id=?", (task_id,)
        ).fetchone()
        if row:
            if anchor != (_digest(db, task_id, *row),):
                raise TaskConflictError("验收关联与原批准清单摘要不一致")
            return list(json.loads(row[0])), row[1]
    if anchor is not None and anchor[0] is not None:
        raise TaskConflictError("缺少本次开工已核实的验收要求")
    return [], None


def check_coverage(
    db: sqlite3.Connection,
    task_id: str,
    checks: Sequence["PilotApprovedCheck"],
    *,
    bind: bool = False,
) -> dict[str, list[str]]:
    keys, stored = _criteria(db, task_id)
    explicit = any(check.acceptance for check in checks)
    _, cases, targets = _read_plan(db, task_id)
    if cases and not explicit:
        raise AcceptanceCoverageError("须显式关联每个场景的验收条件和行为测试")
    if not keys and not explicit:
        check_scenarios(cases, checks, {})
        return {}
    links: dict[str, list[str]] = {key: [] for key in keys}
    for check in checks:
        if not isinstance(check.acceptance, tuple) or not all(
            isinstance(item, str) for item in check.acceptance
        ):
            raise AcceptanceCoverageError("验收项须为原规划中的文字")
        for item in check.acceptance:
            ids = links.get(_key(item))
            if ids is None or check.check_id in ids:
                raise AcceptanceCoverageError("验收项与规划不符或关联重复")
            ids.append(check.check_id)
    if len(keys) == 1 and not explicit:
        if not checks:
            return {}
        links[keys[0]] = [check.check_id for check in checks]
    else:
        behavior = {c.check_id for c in checks if c.operation in ("pytest", "frontend_tests")}
        if any(not behavior.intersection(ids) for ids in links.values()):
            raise AcceptanceCoverageError("每条验收要求须对应至少一个已批准的测试")
    mapping = {f"A{index}": ids for index, ids in enumerate(links.values(), 1)}
    check_scenarios(cases, checks, mapping)
    check_assertions(targets, checks, mapping)
    approved = [c.check_id for c in checks]
    plan: dict[str, object] = {**mapping, "approved": approved}
    if not explicit:
        plan["implicit"] = True
    if stored is not None:
        original = json.loads(stored)
        if original.get("approved") != approved:
            raise TaskConflictError("原批准检查或顺序不符")
        if original != plan:
            raise AcceptanceCoverageError("验收映射与原检查关联不符")
    elif bind:
        db.execute(
            "UPDATE pilot_acceptance SET bindings=? WHERE task_id=?",
            (json.dumps(plan), task_id),
        )
        _seal(db, task_id)
    return mapping


def _bindings(
    db: sqlite3.Connection, task_id: str, ids: tuple[str, ...] | None = None
) -> dict[str, list[str]]:
    keys, raw = _criteria(db, task_id)
    if not keys:
        return {}
    if raw is None:
        if len(keys) == 1:
            return {}
        raise TaskConflictError("缺少原验收关联")
    mapping = json.loads(raw)
    mapping.pop("implicit", None)
    approved = mapping.pop("approved", [])
    if ids is not None and list(ids) != approved:
        raise TaskConflictError("独测缺少原批准检查或顺序不符")
    if list(mapping) != [f"A{i + 1}" for i in range(len(keys))] or not all(mapping.values()):
        raise TaskConflictError("验收关联不完整")
    return dict(mapping)


def review_criteria(
    db: sqlite3.Connection, task_id: str, checks: Sequence["PilotApprovedCheck"]
) -> str:
    mapping = check_coverage(db, task_id, checks)
    if not any(check.acceptance for check in checks):
        return ""
    names = {_key(item): item for check in checks for item in check.acceptance}
    rows = [
        f"{label} {names[key]} -> {', '.join(ids)}"
        for key, (label, ids) in zip(_criteria(db, task_id)[0], mapping.items(), strict=True)
    ]
    rows.extend(
        f"{check.check_id} = {check.operation} {', '.join(check.targets)}".rstrip()
        for check in checks
        if check.acceptance
    )
    scenarios = scenario_rows(db, task_id)
    if scenarios:
        cases = {_key(case.model_dump_json()): case for check in checks for case in check.scenarios}
        rows.append("逐行核实测试断言能识别场景中的错误。T 为独立测试者提出，H 为宿主补充。")
        for row in scenarios:
            case = cases[row.digest]
            rows.append(
                f"{row.origin} {row.criterion} {row.kind} {row.check_id} "
                f"{case.when} → {case.action} → {case.expected}"
            )
    if len(mapping) > 1:
        rows.append(f"逐项通过的 passed summary 须以「{','.join(mapping)} | 」开头，后接单行依据。")
    rows.extend(
        f"{a.criterion} {a.check_id} 宿主核对 {a.test} L{a.line} 版本 {a.version} 断言 {a.expected}"
        for check in checks
        for a in check.assertions
    )
    return "\n".join(rows)


def verify_review_coverage(
    db: sqlite3.Connection, run: "PilotReviewRun", status: str, summary: str
) -> None:
    if status != "passed":
        return
    from .pilot_review import review_supplements
    from .pilot_supplement import supplement_digest
    from .pilot_tester import _read_run

    test = _read_run(db, run.task_id)
    if test is None:
        raise TaskConflictError("缺少同候选独测")
    mapping = _bindings(db, run.task_id, test.run.check_ids)
    if scenario_rows(db, run.task_id) and not mapping:
        raise TaskConflictError("缺少原场景的验收关联")
    if supplements := review_supplements(db, run):
        verdicts = ",".join(f"{label}=passed" for label in mapping)
        prefix = f"{','.join(mapping)} | {verdicts} | {supplement_digest(run, supplements)} | "
        if not mapping or not summary.startswith(prefix) or not summary[len(prefix) :].strip():
            raise AcceptanceCoverageError("补证后须独立核实全部验收项并逐项通过")
    elif len(mapping) > 1:
        labels, _, evidence = summary.partition(" | ")
        if labels != ",".join(mapping) or not evidence.strip():
            raise AcceptanceCoverageError("只读审查未逐项核实全部验收要求")
    if mapping:
        db.execute(
            "UPDATE pilot_acceptance SET review_call_id=? WHERE task_id=?",
            (run.call_id, run.task_id),
        )


def acceptance_evidence(
    db: sqlite3.Connection,
    run: "PilotTesterRun",
    *,
    delivery: bool = False,
    review_call_id: str | None = None,
) -> dict[str, object]:
    from .pilot_codex import is_codex_candidate
    from .pilot_pages import page_statuses, require_page_evidence
    from .pilot_review import _get_review, review_supplements
    from .pilot_tester import _read_run

    test = _read_run(db, run.task_id)
    if not delivery and (test is None or test.run != run):
        return {}
    mapping = _bindings(db, run.task_id, run.check_ids)
    scenarios = scenario_rows(db, run.task_id)
    if len(mapping) <= 1 and not is_codex_candidate(db, run.task_id):
        if not scenarios:
            return {}
    if test is None or test.run != run or not mapping:
        raise TaskConflictError("缺少本次候选的验收证据")
    review = _get_review(db, run.task_id)
    reviewed = db.execute(
        "SELECT review_call_id FROM pilot_acceptance WHERE task_id=?", (run.task_id,)
    ).fetchone()
    passed = (
        review is not None
        and review.state == "passed"
        # 重放历史调用时不能附上后续通过结论。交付始终还要匹配最新签收。
        and (review_call_id is None or review.run.call_id == review_call_id)
        and (
            review.run.developer_call_id,
            review.run.test_call_id,
            review.run.candidate_tree,
            review.run.call_id,
        )
        == (run.developer_call_id, run.call_id, run.candidate_tree, reviewed[0])
    )
    if passed and review:
        review_supplements(db, review.run)
    outcomes = {item.check_id: item.outcome for item in test.results or ()}
    if delivery and (
        not passed
        or test.state != "passed"
        or outcomes != dict.fromkeys(run.check_ids, "passed")
        or any(not set(ids) <= outcomes.keys() for ids in mapping.values())
    ):
        raise TaskConflictError("交付缺少逐项通过的同候选独测或只读审查证据")
    pages = (
        (require_page_evidence(db, run) if delivery else page_statuses(db, run))
        if test.state == "passed"
        else ()
    )
    return {
        label: {
            "checks": {key: outcomes.get(key, "unverified") for key in ids},
            "review_passed": passed,
            **(
                {
                    "pages": [
                        {
                            "layer": item.page.layer,
                            "phase": item.page.phase,
                            "status": "verified"
                            if item.evidence
                            else "missing"
                            if item.pending
                            else "not_verified",
                        }
                        for item in pages
                        if item.criterion == label
                    ]
                }
                if pages
                else {}
            ),
            **(
                {
                    "scenarios": {
                        row.origin: {
                            "kind": row.kind,
                            "check_id": row.check_id,
                            "outcome": outcomes.get(row.check_id, "unverified"),
                        }
                        for row in scenarios
                        if row.criterion == label
                    }
                }
                if scenarios
                else {}
            ),
        }
        for label, ids in mapping.items()
    }
