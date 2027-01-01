"""同候选审查的宿主核对材料。只接受受控标识、确认和原件摘要。"""

import hashlib
import sqlite3
from typing import TYPE_CHECKING, Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StrictBool, TypeAdapter, model_validator

from backend.config import get_development_settings
from workbench.agents.pilot_developer import PilotRunId
from workbench.agents.pilot_scenarios import Criterion, Digest, Entry, PageLayer, PilotAssertion
from workbench.agents.pilot_tester import PilotCandidateTree, PilotCheckId
from workbench.monitor.backend.json_body import parse_unique_json

from .pilot_acceptance import _bindings
from .pilot_developer import require_pilot_write_access
from .pilot_pages import require_page_evidence
from .pilot_scenarios import _hash, scenario_rows, scenario_targets
from .pilot_submissions import _digest, get_pilot_owner, has_recorded_submission, require_pilot_host
from .pilot_test_checks import _stored_check_manifest
from .pilot_tester import _read_progress, _read_run
from .task_store import TaskConflictError, lock_task_store, read_store_snapshot, table_exists

if TYPE_CHECKING:
    from .pilot_review import PilotReviewRun, PilotReviewSnapshot


class _Record(BaseModel):
    model_config = ConfigDict(
        frozen=True,
        strict=True,
        extra="forbid",
        revalidate_instances="always",
        hide_input_in_errors=True,
    )


class CoverageGap(_Record):
    """原宿主对测试角色缺失场景的核对，不批准清单或写入。"""

    criterion: Criterion
    scenario: Annotated[str, Field(pattern=r"^[HT][1-9][0-9]?$")]
    action: Literal["change_test", "change_plan", "change_both", "manual_check"]


class CoverageReview(_Record):
    reference: Digest
    gaps: tuple[CoverageGap, ...] = Field(min_length=1, max_length=32)


def coverage_assertions(
    db: sqlite3.Connection, task: str, gaps: tuple[CoverageGap, ...]
) -> tuple[PilotAssertion, ...]:
    """按原场景逐项取获批断言，同一文件保留多个场景。"""
    cases = {(r.criterion, r.origin): r.check_id for r in scenario_rows(db, task)}
    targets = {
        (a.criterion, a.check_id): a for target in scenario_targets(db, task) for a in target.checks
    }
    assertions = []
    for gap in gaps:
        check = cases.get((gap.criterion, gap.scenario))
        if not check or not (target := targets.get((gap.criterion, check))):
            raise TaskConflictError("缺失场景未绑定获批的测试文件")
        assertions.append(target)
    return tuple(assertions)


class DeferredSuggestion(_Record):
    """只保留影响、预期收益和宿主的无损确认，原意见由宿主保管。"""

    reference: Digest
    impact: Literal["presentation", "maintainability", "efficiency", "usability"]
    benefit: Literal["clarity", "less_repetition", "lower_cost", "easier_verification"]
    no_loss_confirmed: StrictBool

    @model_validator(mode="after")
    def _confirm(self) -> Self:
        if not self.no_loss_confirmed:
            raise ValueError("后置建议须核实不影响正确性、验收和必要保护")
        return self


type ReviewNote = CoverageReview | DeferredSuggestion
_NOTE = TypeAdapter(ReviewNote)


def record_review_note(run: "PilotReviewRun", note: ReviewNote, *, authorized: bool) -> None:
    """核对当前已签收审查，独立记录，不改变验收状态或额度。"""
    from .pilot_review import _get_review, _verify_candidate

    require_pilot_host()
    if authorized is not True or not isinstance(note, (CoverageReview, DeferredSuggestion)):
        raise PermissionError("须由原宿主核实审查及处置依据")
    require_pilot_write_access(get_development_settings())
    note = _NOTE.validate_python(note)
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        _verify_candidate(db, run)
        current = _get_review(db, run.task_id)
        if not current or current.run != run:
            raise TaskConflictError("非当前候选的审查")
        if isinstance(note, CoverageReview):
            detail = current.block_detail
            cases = {(row.criterion, row.origin) for row in scenario_rows(db, run.task_id)}
            gaps = {(gap.criterion, gap.scenario) for gap in note.gaps}
            if (
                not detail
                or detail.category != "missing_test"
                or {gap.criterion for gap in note.gaps} != set(detail.criteria)
                or len(gaps) != len(note.gaps)
                or not gaps <= cases
            ):
                raise TaskConflictError("测试缺口须逐项对应原受阻验收和场景")
        elif current.state != "passed":
            raise TaskConflictError("仅在正式通过后单列无损建议")
        db.execute("""CREATE TABLE IF NOT EXISTS pilot_review_notes (
            call_id TEXT NOT NULL REFERENCES pilot_audit_history(call_id),
            reference TEXT PRIMARY KEY, payload TEXT NOT NULL
        ) STRICT""")
        data = run.call_id, note.model_dump_json()
        old = db.execute(
            "SELECT call_id,payload FROM pilot_review_notes WHERE reference=?", (note.reference,)
        ).fetchone()
        if old is not None and old != data:
            raise TaskConflictError("不能替换原宿主核对记录")
        if old is None:
            db.execute(
                "INSERT INTO pilot_review_notes VALUES (?,?,?)",
                (run.call_id, note.reference, data[1]),
            )


def find_review_notes(run: "PilotReviewRun") -> tuple[ReviewNote, ...]:
    """按原任务与调用回查，不能用单独记录替代审查。"""
    from .pilot_review import _get_review

    require_pilot_host()
    with read_store_snapshot() as db:
        if db is None or not has_recorded_submission(db, run.task_id, get_pilot_owner()):
            raise PermissionError("仅原宿主可回查审查处置")
        review = _get_review(db, run.task_id, call_id=run.call_id)
        if not review or review.run != run:
            raise TaskConflictError("审查处置与原调用不符")
        if not table_exists(db, "pilot_review_notes"):
            return ()
        notes = []
        for reference, payload in db.execute(
            "SELECT reference,payload FROM pilot_review_notes WHERE call_id=? ORDER BY rowid",
            (run.call_id,),
        ):
            parse_unique_json(payload)
            item = _NOTE.validate_json(payload)
            if item.reference != reference:
                raise TaskConflictError("宿主核对记录与原引用不符")
            notes.append(item)
        return tuple(notes)


class CheckSupplement(_Record):
    source: Literal["check"]
    criterion: Criterion
    version: PilotCheckId
    check_id: PilotCheckId
    reference: Digest


class PageSupplement(_Record):
    source: Literal["page"]
    criterion: Criterion
    version: PilotCheckId
    layer: PageLayer
    entry: Entry
    artifact: Digest
    observation_reference: Digest
    reference: Digest


class PilotReviewSupplement(_Record):
    """仅原宿主在原验证已完成、补充原件已核实后显式提交。"""

    task_id: PilotRunId
    developer_call_id: PilotRunId
    test_call_id: PilotRunId
    candidate_tree: PilotCandidateTree
    blocked_call_id: PilotRunId
    check_manifest: Digest
    budget_digest: Digest
    reason: Literal["missing_evidence", "missing_runtime"]
    authorized: StrictBool
    execution_stopped: StrictBool
    verification_completed: StrictBool
    originals_verified: StrictBool
    items: tuple[CheckSupplement | PageSupplement, ...] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def _check_items(self) -> Self:
        if not (
            self.authorized
            and self.execution_stopped
            and self.verification_completed
            and self.originals_verified
        ):
            raise ValueError("须由原宿主确认授权、退出、已做验证并核实原件")
        if len({row.criterion for row in self.items}) != len(self.items):
            raise ValueError("补证验收项重复")
        return self


def supplement_digest(run: "PilotReviewRun", requests: tuple[PilotReviewSupplement, ...]) -> str:
    """按本次只读调用与全部补证原件关联，前次审查的摘要不可复用。"""
    return hashlib.sha256(_digest(run) + b"".join(_digest(r) for r in requests)).hexdigest()


def has_supplement_reference(db: sqlite3.Connection, reference: str, *, own_call: str = "") -> bool:
    """原件引用不能跨任务、跨轮或跨来源复用。同一次认领的回查排除自身。"""
    from .pilot_review import _review_columns

    if "retry_request" not in _review_columns(db):
        return False
    return (
        db.execute(
            "SELECT 1 FROM pilot_audit_history h, json_each(h.retry_request,'$.items') item "
            "WHERE h.retry_request IS NOT NULL AND h.call_id<>? "
            "AND json_extract(item.value,'$.reference')=? LIMIT 1",
            (own_call, reference),
        ).fetchone()
        is not None
    )


def verify_supplement(
    db: sqlite3.Connection,
    previous: "PilotReviewSnapshot",
    request: PilotReviewSupplement,
    references: set[str],
    *,
    call_id: str,
) -> None:
    """认领及后续核验均回读同一独测的正式结果、冻结目标和审前原件。"""
    run = previous.run
    detail = previous.block_detail
    test = _read_run(db, run.task_id)
    if (
        previous.state != "blocked"
        or not detail
        or detail.category != request.reason
        or set(detail.criteria) != {item.criterion for item in request.items}
        or request.blocked_call_id != run.call_id
        or request.task_id != run.task_id
        or request.developer_call_id != run.developer_call_id
        or request.test_call_id != run.test_call_id
        or request.candidate_tree != run.candidate_tree
        or not test
        or test.state != "passed"
        or test.run.call_id != run.test_call_id
        or test.run.developer_call_id != run.developer_call_id
        or test.run.candidate_tree != run.candidate_tree
    ):
        raise TaskConflictError("业务补证须逐项对应同候选受阻原因和独测原件")
    progress = _read_progress(db, test.run)
    if (
        _stored_check_manifest(db, run.task_id) != (bytes.fromhex(request.check_manifest),)
        or not progress
        or progress[0].hex() != request.budget_digest
        or not test.results
        or progress[1] != test.results
    ):
        raise TaskConflictError("补证缺少原清单、预算或已签收的完整独测")
    mapping = _bindings(db, run.task_id, test.run.check_ids)
    targets = {target.criterion: target for target in scenario_targets(db, run.task_id)}
    pages = {
        (row.criterion, row.page.layer, row.page.entry): row.evidence
        for row in require_page_evidence(db, test.run)
        if row.evidence
    }
    references.update((request.check_manifest, request.budget_digest))
    for page in pages.values():
        references.update((page.reference, page.build_reference, page.artifact))
    for item in request.items:
        target = targets.get(item.criterion)
        if (
            not target
            or target.version != _hash(item.version)
            or item.reference in references
            or has_supplement_reference(db, item.reference, own_call=call_id)
            or table_exists(db, "pilot_page_checks")
            and db.execute(
                "SELECT 1 FROM pilot_page_checks WHERE ? IN (reference,"
                "json_extract(payload,'$.build_reference'),json_extract(payload,'$.artifact')) "
                "LIMIT 1",
                (item.reference,),
            ).fetchone()
        ):
            raise TaskConflictError("补证须关联原验收版本并提供新的独立原件引用")
        references.add(item.reference)
        if isinstance(item, PageSupplement):
            original = pages.get((item.criterion, item.layer, item.entry))
            if (
                request.reason != "missing_runtime"
                or not original
                or item.artifact != original.artifact
                or item.observation_reference != original.reference
            ):
                raise TaskConflictError("运行补证须对应同一目标的审前实测")
        elif (
            request.reason != "missing_evidence"
            or item.check_id not in mapping.get(item.criterion, ())
            or not any(check.check_id == item.check_id for check in target.checks)
        ):
            raise TaskConflictError("验收补证须对应已正式通过的行为断言")
