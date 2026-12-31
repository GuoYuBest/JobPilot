"""原宿主核对的桌面实测。按独测调用和目标分别签收，不执行页面或发布操作。"""

import hashlib
import sqlite3
from datetime import UTC, datetime
from typing import TYPE_CHECKING, NamedTuple

from pydantic import AwareDatetime, BaseModel, ConfigDict

from workbench.agents.pilot_developer import PilotRunId
from workbench.agents.pilot_scenarios import (
    Criterion,
    Digest,
    Entry,
    PageLayer,
    PageReading,
    PilotPage,
    PilotTarget,
)
from workbench.agents.pilot_tester import PilotCandidateTree, PilotCheckId
from workbench.monitor.backend.json_body import parse_unique_json

from .pilot_scenarios import _hash, bind_artifact, scenario_targets
from .pilot_submissions import _digest, get_pilot_owner, has_recorded_submission, require_pilot_host
from .pilot_tester import PilotTesterRun, _read_run
from .task_store import TaskConflictError, lock_task_store, read_store_snapshot, table_exists

if TYPE_CHECKING:
    from .pilot_review import PilotReviewRun


class _Record(BaseModel):
    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        strict=True,
        hide_input_in_errors=True,
        revalidate_instances="always",
    )


class PageVisit(_Record):
    """一次访问的产物摘要及可比较的实测值。"""

    artifact: Digest
    observed_at: AwareDatetime
    reading: PageReading


class PageEvidence(_Record):
    """只接收宿主核过原件的摘要和数值。执行者必须是本轮原宿主。"""

    test: PilotTesterRun
    criterion: Criterion
    layer: PageLayer
    entry: Entry
    version: PilotCheckId
    executor: PilotRunId
    artifact_tree: PilotCandidateTree
    artifact: Digest
    build_reference: Digest
    direct: PageVisit
    refresh: PageVisit
    reference: Digest


class PageStatus(NamedTuple):
    criterion: str
    page: PilotPage
    evidence: PageEvidence | None

    @property
    def pending(self) -> bool:
        return self.page.phase == "before_review" and self.evidence is None


def open_page_checks(db: sqlite3.Connection, run: PilotTesterRun) -> None:
    """只在本候选独测通过的事务中开放签收。历史调用不随新候选重用。"""
    targets = scenario_targets(db, run.task_id)
    if not any(t.pages for t in targets):
        return
    db.execute("""CREATE TABLE IF NOT EXISTS pilot_page_checks (
        test_call TEXT NOT NULL, criterion TEXT NOT NULL, layer TEXT NOT NULL, entry TEXT NOT NULL,
        opened TEXT NOT NULL, payload TEXT, reference TEXT UNIQUE, seal BLOB,
        PRIMARY KEY(test_call,criterion,layer,entry)
    ) STRICT""")
    opened = datetime.now(UTC).isoformat()
    db.executemany(
        "INSERT INTO pilot_page_checks(test_call,criterion,layer,entry,opened) VALUES(?,?,?,?,?)",
        [
            (run.call_id, t.criterion, p.layer, p.entry, opened)
            for t in targets
            for p in t.pages
            if p.phase == "before_review"
        ],
    )


def _verify(
    evidence: PageEvidence,
    run: PilotTesterRun,
    target: PilotTarget,
    page: PilotPage,
    owner: str,
    opened: str,
) -> None:
    if (
        evidence.test != run
        or evidence.criterion != target.criterion
        or evidence.executor != owner
        or evidence.layer != page.layer
        or evidence.entry != page.entry
        or page.phase != "before_review"
        or _hash(evidence.version) != target.version
        or evidence.artifact_tree != run.candidate_tree
        or page.artifact not in ("candidate", evidence.artifact)
        or evidence.build_reference == evidence.reference
        or not datetime.fromisoformat(opened)
        <= evidence.direct.observed_at
        < evidence.refresh.observed_at
        <= datetime.now(UTC)
    ):
        raise TaskConflictError(f"{target.criterion} 实测归属、版本、产物关联或时点不符")
    for visit in (evidence.direct, evidence.refresh):
        if visit.artifact != evidence.artifact or visit.reading != page.expected:
            raise TaskConflictError(f"{target.criterion} 直达或刷新与目标产物或页面预期不符")


def _key(run: PilotTesterRun, label: str, page: PilotPage) -> tuple[str, str, str, str]:
    return run.call_id, label, page.layer, page.entry


def _seal(run: PilotTesterRun, target: PilotTarget, opened: str, payload: str) -> bytes:
    return hashlib.sha256(
        _digest(run) + _digest(target) + opened.encode() + payload.encode()
    ).digest()


def _record(
    db: sqlite3.Connection, run: PilotTesterRun, label: str, page: PilotPage
) -> tuple[str, str | None, str | None, bytes | None]:
    row = (
        db.execute(
            "SELECT opened,payload,reference,seal FROM pilot_page_checks "
            "WHERE test_call=? AND criterion=? AND layer=? AND entry=?",
            _key(run, label, page),
        ).fetchone()
        if table_exists(db, "pilot_page_checks")
        else None
    )
    if not row:
        raise TaskConflictError(f"{label} 缺少本次独测的页面核对记录")
    return row[0], row[1], row[2], row[3]


def record_page_evidence(evidence: PageEvidence, *, authorized: bool) -> None:
    """原宿主按已核实的实测原件签收。不能替换已有证据，不能自行启动审查。"""
    from backend.config import get_development_settings

    from .pilot_developer import require_pilot_write_access
    from .pilot_quality import _verify_tested_tree
    from .pilot_review import _get_review
    from .pilot_supplement import has_supplement_reference

    require_pilot_host()
    if authorized is not True or not isinstance(evidence, PageEvidence):
        raise PermissionError("须由原宿主授权并核对完整实测原件")
    require_pilot_write_access(get_development_settings())
    evidence = PageEvidence.model_validate(evidence)
    owner = get_pilot_owner()
    run = evidence.test
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        saved = _read_run(db, run.task_id)
        if not saved or saved.state != "passed" or saved.run != run:
            raise TaskConflictError("页面验证须在当前候选独测通过后")
        if not has_recorded_submission(db, run.task_id, owner):
            raise PermissionError("仅原宿主可提交页面实测")
        if _get_review(db, run.task_id, test_call_id=run.call_id):
            raise TaskConflictError("已认领审查，不能补写页面记录")
        for target in scenario_targets(db, run.task_id):
            if target.criterion != evidence.criterion:
                continue
            for page in target.pages:
                if (page.layer, page.entry) != (evidence.layer, evidence.entry):
                    continue
                opened, old, _, _ = _record(db, run, target.criterion, page)
                _verify(evidence, run, target, page, owner, opened)
                if (
                    old is not None
                    or any(
                        has_supplement_reference(db, value)
                        for value in (
                            evidence.reference,
                            evidence.build_reference,
                            evidence.artifact,
                        )
                    )
                    or db.execute(
                        "SELECT 1 FROM pilot_page_checks WHERE reference=?", (evidence.reference,)
                    ).fetchone()
                ):
                    raise TaskConflictError("不能重用或替换原页面凭据")
                _verify_tested_tree(db, run)
                payload = evidence.model_dump_json()
                db.execute(
                    "UPDATE pilot_page_checks SET payload=?,reference=?,seal=? "
                    "WHERE test_call=? AND criterion=? AND layer=? AND entry=?",
                    (
                        payload,
                        evidence.reference,
                        _seal(run, target, opened, payload),
                        *_key(run, target.criterion, page),
                    ),
                )
                # 在签收事务内交叉核对同一目标的构建和服务，冲突即回滚。
                page_statuses(db, run)
                return
        raise TaskConflictError("页面未绑定到本次验收目标")


def page_statuses(db: sqlite3.Connection, run: PilotTesterRun) -> tuple[PageStatus, ...]:
    """监测、审查和交付共用同一份原件核对。只读查询不依赖当前桌面进程身份。"""
    targets = scenario_targets(db, run.task_id)
    if not any(t.pages for t in targets):
        return ()
    from .pilot_acceptance import _bindings

    mapping = _bindings(db, run.task_id, run.check_ids)
    owner = db.execute(
        "SELECT owner FROM pilot_submissions WHERE task_id=?", (run.task_id,)
    ).fetchone()
    if not owner or set(mapping) != {t.criterion for t in targets}:
        raise TaskConflictError("缺少原宿主或原验收范围")
    statuses = []
    artifacts: dict[tuple[str, str], str] = {}
    for target in targets:
        label = target.criterion
        for page in target.pages:
            evidence = None
            if page.phase == "before_review":
                opened, payload, reference, seal = _record(db, run, label, page)
                if payload is not None:
                    if seal != _seal(run, target, opened, payload):
                        raise TaskConflictError(f"{label} 页面证据已变更")
                    parse_unique_json(payload)
                    evidence = PageEvidence.model_validate_json(payload)
                    if evidence.reference != reference:
                        raise TaskConflictError(f"{label} 页面引用不一致")
                    _verify(evidence, run, target, page, owner[0], opened)
            artifact = evidence.artifact if evidence else page.artifact
            if not bind_artifact(artifacts, target.version, page, artifact):
                raise TaskConflictError(f"{label} 同一入口的构建与服务产物不一致")
            statuses.append(PageStatus(label, page, evidence))
    return tuple(statuses)


def require_page_evidence(db: sqlite3.Connection, run: PilotTesterRun) -> tuple[PageStatus, ...]:
    statuses = page_statuses(db, run)
    for row in statuses:
        if row.pending:
            raise TaskConflictError(f"{row.criterion} 待桌面宿主提供同版本的直达与刷新实测")
    return statuses


def review_page_context(review: "PilotReviewRun") -> dict[str, object]:
    """核准的只读上下文。由原生角色入口在每次初审和续审重新提取。"""
    from .pilot_review import _get_review, review_supplements
    from .pilot_supplement import supplement_digest

    require_pilot_host()
    with read_store_snapshot() as db:
        if db is None or not has_recorded_submission(db, review.task_id, get_pilot_owner()):
            raise PermissionError("缺少原宿主的审查任务")
        audit = _get_review(db, review.task_id, call_id=review.call_id)
        if not audit or audit.run != review:
            raise TaskConflictError("无法核实审查原调用")
        test = _read_run(db, review.task_id)
        if (
            not test
            or test.state != "passed"
            or test.run.call_id != review.test_call_id
            or test.run.developer_call_id != review.developer_call_id
            or test.run.candidate_tree != review.candidate_tree
        ):
            raise TaskConflictError("缺少同候选独测原件")
        rows = require_page_evidence(db, test.run)
        context: dict[str, object] = {}
        if supplements := review_supplements(db, review):
            context["review_supplements"] = [
                request.model_dump(mode="json", include={"blocked_call_id", "reason", "items"})
                for request in supplements
            ]
            context["supplement_digest"] = supplement_digest(review, supplements)
        if rows:
            context["page_evidence"] = [
                {
                    "criterion": row.criterion,
                    "target": row.page.model_dump(),
                    "observations": row.evidence.model_dump(mode="json", exclude={"test"})
                    if row.evidence
                    else "发布后另验，本次未验证",
                }
                for row in rows
            ]
        return context
