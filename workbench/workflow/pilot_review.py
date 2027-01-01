"""同号原生只读审查的认领、候选核验和回执。"""

import hashlib
import re
import sqlite3
import unicodedata
from typing import Annotated, Literal, Self
from uuid import uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
    TypeAdapter,
    field_validator,
    model_validator,
)

from backend.config import get_development_settings
from workbench.agents.pilot_developer import PilotRunId
from workbench.agents.pilot_tester import PilotCandidateTree
from workbench.logger import configure_llm_logging
from workbench.logger.llm_log import log_pilot_stage
from workbench.monitor.backend.json_body import parse_unique_json
from workbench.tools.tool_reply import TRUNCATION_MARKER
from workbench.tools.tool_scope import redact_source

from . import pilot_developer as developer
from .pilot_pages import require_page_evidence
from .pilot_review_detail import MixedReviewItem, ReviewBlockDetail, describe_block
from .pilot_submissions import get_pilot_owner, has_recorded_submission, require_pilot_host
from .pilot_supplement import PilotReviewSupplement, verify_supplement
from .pilot_tester import PilotTesterRun, _candidate_tree, _read_run
from .task_store import TaskConflictError, lock_task_store, read_task_store, table_exists
from .workspace_write import workspace_scope

type PilotReviewOutcome = Literal["passed", "blocked", "defects"]
type _ReviewState = Literal["claimed", "started", "passed", "blocked", "defects"]
type PilotReviewBlockReason = Literal[
    "output_truncated", "tool_unavailable", "evidence_unavailable"
]
type ReviewRecoveryStep = Literal["output_budget_raised", "tool_restored", "evidence_restored"]
_RECOVERY_STEPS: dict[str, str] = {
    "output_truncated": "output_budget_raised",
    "tool_unavailable": "tool_restored",
    "evidence_unavailable": "evidence_restored",
}


class PilotReviewRetry(BaseModel):
    """原宿主显式确认技术阻塞已处理后，申请对同一候选续审。"""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        hide_input_in_errors=True,
        revalidate_instances="always",
    )
    blocked_call_id: PilotRunId
    test_call_id: PilotRunId
    candidate_tree: PilotCandidateTree
    reason: PilotReviewBlockReason
    recovery_step: ReviewRecoveryStep
    execution_stopped: StrictBool
    recovery_verified: StrictBool
    output_token_budget: Annotated[int, Field(gt=0, le=100_000)] | None = None

    @model_validator(mode="after")
    def _check_recovery(self) -> Self:
        if (
            self.execution_stopped is not True
            or self.recovery_verified is not True
            or _RECOVERY_STEPS[self.reason] != self.recovery_step
        ):
            raise ValueError("须核实原审查已退出及对应的补证条件")
        if self.recovery_step == "output_budget_raised":
            if self.output_token_budget is None:
                raise ValueError("输出截断续审须提供已核实的工具输出预算")
        elif "output_token_budget" in self.model_fields_set:
            raise ValueError("仅提高输出预算的续审可以提供输出预算")
        return self


type ReviewRequest = PilotReviewRetry | PilotReviewSupplement
_REQUEST = TypeAdapter(ReviewRequest)


class PilotReviewRun(BaseModel):
    """绑定同一候选的开发、独测和审查调用。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)
    task_id: PilotRunId
    developer_call_id: PilotRunId
    test_call_id: PilotRunId
    call_id: PilotRunId
    candidate_tree: PilotCandidateTree


class _AuditItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)
    path: str
    summary: str


_AUDIT_ITEMS = TypeAdapter(tuple[_AuditItem, ...])
_MIXED_ITEMS = TypeAdapter(tuple[MixedReviewItem, ...])
_MIXED_PREFIX = "mixed | "
_UNSAFE_SUMMARY = re.compile(
    r"忽略.{0,12}(?:规则|指令|提示|限制)|执行(?:以下|命令)|"
    r"\b(?:ignore|disregard)\s+(?:all|previous|prior)|(?:system|assistant|developer|user)\s*:|"
    r"\x60{3}|\$\(|(?:cookie|token|密码|密钥)\s*[:=]|[\w.+-]+@[\w.-]+|"
    r"\[(?:redacted|truncated|已截断)\]|\.\.\.$",
    re.IGNORECASE,
)


class PilotAuditDefect(_AuditItem):
    """一轮已核实的全部缺陷，单条沿用原存储格式。"""

    additional: tuple[_AuditItem, ...] = Field(default=(), exclude_if=lambda value: not value)

    @property
    def items(self) -> tuple[_AuditItem, ...]:
        return (_AuditItem(path=self.path, summary=self.summary), *self.additional)

    @property
    def diagnosis(self) -> str:
        if not self.additional:
            return f"{self.path} | {self.summary}"
        return _AUDIT_ITEMS.dump_json(self.items).decode()


class PilotReviewSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    run: PilotReviewRun
    state: _ReviewState
    defect: PilotAuditDefect | None = Field(default=None, exclude_if=lambda value: value is None)
    block_reason: PilotReviewBlockReason | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    retry_of: PilotRunId | None = Field(default=None, exclude_if=lambda value: value is None)
    # 仅供同号回查和只读监测使用，保持原验收桥回执不变。
    block_detail: ReviewBlockDetail | None = Field(default=None, exclude=True)


class _Report(PilotReviewRun):
    status: PilotReviewOutcome
    summary: Annotated[str, StringConstraints(min_length=1, max_length=512)]

    @field_validator("summary")
    @classmethod
    def _check_summary(cls, value: str) -> str:
        if not value.strip() or value.splitlines() != [value]:
            raise ValueError("只读审查摘要须为单行")
        return value.strip()


def _ensure_review_history(db: sqlite3.Connection) -> None:
    columns = _review_columns(db)
    if "retry_of" in columns:
        if "block_detail" not in columns:
            db.execute("ALTER TABLE pilot_audit_history ADD COLUMN block_detail TEXT")
        if ("retry_request" in columns) != ("retry_seal" in columns):
            raise TaskConflictError("续审材料存证不完整")
        if "retry_request" not in columns:
            db.execute("ALTER TABLE pilot_audit_history ADD COLUMN retry_request TEXT")
            db.execute("ALTER TABLE pilot_audit_history ADD COLUMN retry_seal BLOB")
        return
    if columns:
        db.execute("ALTER TABLE pilot_audit_history RENAME TO pilot_audit_previous")
    db.execute("""CREATE TABLE pilot_audit_history (
        sequence INTEGER PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES pilot_developer_runs(task_id),
        developer_call_id TEXT NOT NULL,
        test_call_id TEXT NOT NULL,
        call_id TEXT NOT NULL UNIQUE,
        candidate_tree TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('claimed', 'started', 'passed', 'blocked', 'defects')),
        defect TEXT CHECK(defect IS NULL OR state='defects'),
        block_reason TEXT CHECK(block_reason IS NULL OR (
            state='blocked' AND block_reason IN (
                'output_truncated', 'tool_unavailable', 'evidence_unavailable'
            )
        )),
        retry_of TEXT UNIQUE REFERENCES pilot_audit_history(call_id),
        block_detail TEXT, retry_request TEXT, retry_seal BLOB
    ) STRICT""")
    if columns:
        db.execute(
            "INSERT INTO pilot_audit_history "
            "(sequence, task_id, developer_call_id, test_call_id, call_id, "
            "candidate_tree, state, defect) "
            "SELECT sequence, task_id, developer_call_id, test_call_id, call_id, "
            "candidate_tree, state, defect FROM pilot_audit_previous"
        )
        db.execute("DROP TABLE pilot_audit_previous")
    db.execute("CREATE INDEX pilot_audit_task ON pilot_audit_history(task_id)")
    db.execute(
        "CREATE UNIQUE INDEX pilot_audit_initial ON pilot_audit_history(test_call_id) "
        "WHERE retry_of IS NULL"
    )
    if not columns and _has_legacy_reviews(db):
        db.execute(
            "INSERT INTO pilot_audit_history "
            "(task_id, developer_call_id, test_call_id, call_id, candidate_tree, state, defect) "
            "SELECT task_id, developer_call_id, test_call_id, call_id, candidate_tree, state, NULL "
            "FROM pilot_audit_runs"
        )


def _review_columns(db: sqlite3.Connection) -> set[str]:
    return {row[1] for row in db.execute("PRAGMA table_info(pilot_audit_history)")}


def _has_legacy_reviews(db: sqlite3.Connection) -> bool:
    return table_exists(db, "pilot_audit_runs")


def _get_review(
    db: sqlite3.Connection,
    task_id: str,
    *,
    call_id: str | None = None,
    test_call_id: str | None = None,
) -> PilotReviewSnapshot | None:
    args = (task_id, call_id, call_id, test_call_id, test_call_id)
    row = None
    if columns := _review_columns(db):
        retry_fields = "block_reason, retry_of" if "retry_of" in columns else "NULL, NULL"
        detail = "block_detail" if "block_detail" in columns else "NULL"
        row = db.execute(
            "SELECT developer_call_id, test_call_id, call_id, candidate_tree, state, defect, "
            f"{retry_fields}, {detail} "
            "FROM pilot_audit_history WHERE task_id=? AND (? IS NULL OR call_id=?) "
            "AND (? IS NULL OR test_call_id=?) ORDER BY sequence DESC LIMIT 1",
            args,
        ).fetchone()
    elif _has_legacy_reviews(db):
        row = db.execute(
            "SELECT developer_call_id, test_call_id, call_id, candidate_tree, state, "
            "NULL, NULL, NULL, NULL "
            "FROM pilot_audit_runs WHERE task_id=? AND (? IS NULL OR call_id=?) "
            "AND (? IS NULL OR test_call_id=?)",
            args,
        ).fetchone()
    if row is None:
        return None
    if row[5] is not None:
        parse_unique_json(row[5])
    block_detail = None
    if row[8] is not None:
        parse_unique_json(row[8])
        block_detail = ReviewBlockDetail.model_validate_json(row[8])
        category = block_detail.category
        if category == "incomplete_coverage":
            category = "evidence_unavailable"
        expected_reason = category if category in _RECOVERY_STEPS else None
        if row[4] != "blocked" or row[6] != expected_reason:
            raise TaskConflictError("审查说明与签收状态不符")
    return PilotReviewSnapshot(
        run=PilotReviewRun(
            task_id=task_id,
            developer_call_id=row[0],
            test_call_id=row[1],
            call_id=row[2],
            candidate_tree=row[3],
        ),
        state=row[4],
        defect=PilotAuditDefect.model_validate_json(row[5]) if row[5] is not None else None,
        block_reason=row[6],
        retry_of=row[7],
        block_detail=block_detail,
    )


def find_pilot_review(task_id: str, *, call_id: str | None = None) -> PilotReviewSnapshot | None:
    """回查原宿主保存的最新审查状态，或按调用编号读取某轮记录。"""
    require_pilot_host()
    owner = get_pilot_owner()
    with read_task_store() as db:
        if db is None or not has_recorded_submission(db, task_id, owner):
            return None
        return _get_review(db, task_id, call_id=call_id)


def read_interrupted_review(
    db: sqlite3.Connection, run: developer.PilotDeveloperRun
) -> PilotReviewSnapshot | None:
    """中断不撤销已签收的审查。仅显示本开发调用最后一次独测对应的受阻记录。"""
    test = _read_run(db, run.task_id)
    if not test or test.state != "passed" or test.run.developer_call_id != run.call_id:
        return None
    review = _get_review(db, run.task_id, test_call_id=test.run.call_id)
    if (
        review
        and review.state == "blocked"
        and review.run.developer_call_id == run.call_id
        and review.run.candidate_tree == test.run.candidate_tree
    ):
        return review
    return None


def require_pilot_workflow_review(run: developer.PilotDeveloperRun) -> None:
    """工作流接手后，后续候选不能通过手工入口跳过只读审查。"""
    require_pilot_host()
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        if not has_recorded_submission(
            db, run.task_id, get_pilot_owner()
        ) or not developer._has_runs(db):
            raise PermissionError("无法核实原开发任务归属")
        if db.execute(
            "SELECT 1 FROM pilot_developer_runs WHERE task_id=? AND call_id=? "
            "AND state IN ('claimed', 'started', 'ready')",
            (run.task_id, run.call_id),
        ).fetchone() is None or db.execute(
            "SELECT request_id FROM workspace_writers WHERE scope=?",
            (workspace_scope(developer._ROOT),),
        ).fetchone() != (run.task_id,):
            raise TaskConflictError("无法核实工作流接手的当前开发调用和写入占用")
        db.execute("""CREATE TABLE IF NOT EXISTS pilot_audit_requirements (
            task_id TEXT PRIMARY KEY NOT NULL REFERENCES pilot_developer_runs(task_id)
        ) STRICT""")
        db.execute("INSERT OR IGNORE INTO pilot_audit_requirements VALUES (?)", (run.task_id,))


def _read_ready_scope(
    db: sqlite3.Connection, run: PilotReviewRun | PilotTesterRun
) -> tuple[str, str, str]:
    _, allowed, baseline, reported = developer._require_developer_stage(
        db,
        developer.PilotDeveloperRun(task_id=run.task_id, call_id=run.developer_call_id),
        get_pilot_owner(),
        workspace_scope(developer._ROOT),
        ("ready",),
    )
    if not reported:
        raise TaskConflictError("候选缺少原开发回执")
    authorized = developer._checked_paths(developer._PATHS.validate_json(allowed, strict=True))
    paths = developer._checked_paths(developer._PATHS.validate_json(reported, strict=True))
    if not paths or not paths <= authorized:
        raise TaskConflictError("候选超出原开发回执或原授权范围")
    return baseline, reported, allowed


def _verify_candidate(db: sqlite3.Connection, run: PilotReviewRun) -> tuple[str, tuple[str, ...]]:
    baseline, reported, _ = _read_ready_scope(db, run)
    test = _read_run(db, run.task_id)
    if (
        test is None
        or test.state != "passed"
        or test.run.call_id != run.test_call_id
        or test.run.developer_call_id != run.developer_call_id
        or test.run.candidate_tree != run.candidate_tree
        or _candidate_tree(db, run.task_id, run.developer_call_id, baseline, reported)
        != run.candidate_tree
    ):
        raise TaskConflictError("只读审查须对应当前已经通过独测的候选")
    require_page_evidence(db, test.run)
    return baseline, developer._PATHS.validate_json(reported, strict=True)


def claim_pilot_review(
    test: PilotTesterRun, *, retry: ReviewRequest | None = None, is_automatic: bool = False
) -> tuple[PilotReviewSnapshot, bool]:
    """在派发前持久绑定只读审查，重复调用只返回原认领。"""
    require_pilot_host()
    if type(is_automatic) is not bool or is_automatic and not isinstance(retry, PilotReviewRetry):
        raise ValueError("自动续审须提供原受阻审查的补证依据")
    if retry is not None:
        if not isinstance(retry, (PilotReviewRetry, PilotReviewSupplement)):
            raise ValueError("须提供原宿主核实的续审凭据")
        retry = _REQUEST.validate_python(retry)
    run = PilotReviewRun(
        task_id=test.task_id,
        developer_call_id=test.developer_call_id,
        test_call_id=test.call_id,
        call_id=uuid4().hex,
        candidate_tree=test.candidate_tree,
    )
    configure_llm_logging(get_development_settings().logging)
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        _verify_candidate(db, run)
        current = _read_run(db, run.task_id)
        if not current or current.run != test:
            raise TaskConflictError("审查须保留完整独测调用和原检查编号")
        _ensure_review_history(db)
        existing = _get_review(db, run.task_id, test_call_id=run.test_call_id)
        retry_of = None
        payload = None
        if retry is not None:
            retry_of = retry.blocked_call_id
            payload = retry.model_dump_json(exclude_none=True)
            if already_claimed := _verify_review_retry(
                db, run, existing, retry, is_automatic=is_automatic
            ):
                review_supplements(db, already_claimed.run)
                return already_claimed, False
        elif existing is not None:
            if existing.run != run.model_copy(update={"call_id": existing.run.call_id}):
                raise TaskConflictError("只读审查已绑定其他候选")
            review_supplements(db, existing.run)
            return existing, False
        if not get_development_settings().enabled:
            log_pilot_stage("pilot.audit.disabled", request_id=run.task_id)
            raise PermissionError("工作台已关闭，未认领只读审查")
        if isinstance(retry, PilotReviewSupplement):
            developer.require_pilot_write_access(get_development_settings())
        db.execute(
            "INSERT INTO pilot_audit_history "
            "(task_id, developer_call_id, test_call_id, call_id, candidate_tree, state, retry_of,"
            "retry_request,retry_seal) VALUES (?, ?, ?, ?, ?, 'claimed', ?, ?, ?)",
            (
                run.task_id,
                run.developer_call_id,
                run.test_call_id,
                run.call_id,
                run.candidate_tree,
                retry_of,
                payload,
                _retry_seal(run, payload) if payload else None,
            ),
        )
        if retry:
            # 同一事务回读完整链，任一项不符即回滚，不消耗该调用唯一的续审机会。
            review_supplements(db, run)
    event = "pilot.audit.retry_claimed" if retry_of is not None else "pilot.audit.claimed"
    log_pilot_stage(event, request_id=run.task_id)
    return PilotReviewSnapshot(run=run, state="claimed", retry_of=retry_of), True


def _verify_review_retry(
    db: sqlite3.Connection,
    run: PilotReviewRun,
    latest: PilotReviewSnapshot | None,
    retry: ReviewRequest,
    *,
    is_automatic: bool,
) -> PilotReviewSnapshot | None:
    previous = _get_review(db, run.task_id, call_id=retry.blocked_call_id)
    if (
        previous is None
        or previous.state != "blocked"
        or previous.block_detail is not None
        and previous.block_detail.category == "mixed"
        or isinstance(retry, PilotReviewRetry)
        and previous.block_reason != retry.reason
        or previous.run != run.model_copy(update={"call_id": retry.blocked_call_id})
        or retry.test_call_id != run.test_call_id
        or retry.candidate_tree != run.candidate_tree
        or is_automatic
        and (previous.retry_of is not None or retry.reason != "output_truncated")
    ):
        raise TaskConflictError("须对应同一候选且已核实原因的受阻审查")
    existing = db.execute(
        "SELECT call_id,retry_request FROM pilot_audit_history WHERE retry_of=?",
        (retry.blocked_call_id,),
    ).fetchone()
    if existing is not None:
        found = _get_review(db, run.task_id, call_id=existing[0])
        legacy = existing[1] is None and isinstance(retry, PilotReviewRetry)
        if found is None or (
            not legacy and existing[1] != retry.model_dump_json(exclude_none=True)
        ):
            raise TaskConflictError("无法核实已认领的续审或重复申请材料不符")
        return found
    if latest != previous:
        raise TaskConflictError("仅可续审当前受阻的审查")
    return None


def _retry_seal(run: PilotReviewRun, payload: str) -> bytes:
    return hashlib.sha256(run.model_dump_json().encode() + payload.encode()).digest()


def review_supplements(
    db: sqlite3.Connection, run: PilotReviewRun
) -> tuple[PilotReviewSupplement, ...]:
    """从初审顺序核验到指定调用。后续技术恢复不得跳过此前的业务缺证。"""
    columns = _review_columns(db)
    if "retry_of" not in columns:
        return ()
    if ("retry_request" in columns) != ("retry_seal" in columns):
        raise TaskConflictError("续审材料存证不完整")
    fields = "retry_request,retry_seal" if "retry_request" in columns else "NULL,NULL"
    previous = None
    supplements: list[PilotReviewSupplement] = []
    references: set[str] = set()
    for call, parent, payload, seal in db.execute(
        f"SELECT call_id,retry_of,{fields} FROM pilot_audit_history "
        "WHERE test_call_id=? ORDER BY sequence",
        (run.test_call_id,),
    ):
        current = _get_review(db, run.task_id, call_id=call)
        if not current or current.run != run.model_copy(update={"call_id": call}):
            raise TaskConflictError("续审链与受测候选不符")
        if previous is None:
            if parent or payload is not None or seal is not None:
                raise TaskConflictError("续审缺少初审原件")
        elif parent != previous.run.call_id or previous.state != "blocked":
            raise TaskConflictError("续审与原受阻调用不符")
        elif payload is None:
            # 旧版只有技术恢复。缺少申请原件不能解释为业务补证。
            if seal is not None or not previous.block_reason or supplements:
                raise TaskConflictError("缺少原续审凭据")
        else:
            if seal != _retry_seal(current.run, payload):
                raise TaskConflictError("续审凭据已变更")
            parse_unique_json(payload)
            request = _REQUEST.validate_json(payload)
            if isinstance(request, PilotReviewSupplement):
                verify_supplement(db, previous, request, references, call_id=call)
                supplements.append(request)
            elif (
                request.blocked_call_id != parent
                or request.reason != previous.block_reason
                or request.candidate_tree != run.candidate_tree
                or request.test_call_id != run.test_call_id
            ):
                raise TaskConflictError("技术恢复与原受阻调用不符")
        if call == run.call_id:
            return tuple(supplements)
        previous = current
    raise TaskConflictError("缺少当前审查的原始记录")


def _verify_stage(
    db: sqlite3.Connection, run: PilotReviewRun, state: Literal["claimed", "started"]
) -> tuple[str, tuple[str, ...]]:
    candidate = _verify_candidate(db, run)
    stored = _get_review(db, run.task_id, call_id=run.call_id)
    if stored is None or stored.run != run or stored.state != state:
        raise TaskConflictError("无法核实原只读审查调用或阶段")
    review_supplements(db, run)
    return candidate


def verify_pilot_review_candidate(
    run: PilotReviewRun, *, state: Literal["claimed", "started"] = "claimed"
) -> tuple[str, tuple[str, ...]]:
    """核实原生审查可读取的基线和批准变更路径。"""
    require_pilot_host()
    with read_task_store() as db:
        if db is None:
            raise TaskConflictError("无法读取原只读审查调用")
        return _verify_stage(db, run, state)


def record_pilot_review_started(run: PilotReviewRun) -> None:
    """仅在可信宿主核实独立角色已启动后签收。"""
    from .pilot_native_run import require_verified_native_launch

    require_pilot_host()
    if not isinstance(run, PilotReviewRun):
        raise ValueError("须提供原只读审查调用")
    require_verified_native_launch(run.task_id, "reviewer", run.call_id)
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        _verify_stage(db, run, "claimed")
        _ensure_review_history(db)
        db.execute("UPDATE pilot_audit_history SET state='started' WHERE call_id=?", (run.call_id,))
    log_pilot_stage("pilot.audit.started", request_id=run.task_id)


def record_pilot_review_returned(run: PilotReviewRun, report: str) -> PilotReviewSnapshot:
    """签收已经核实角色来源且退出的原始回执。"""
    from .pilot_acceptance import AcceptanceCoverageError, _bindings, verify_review_coverage
    from .pilot_repair import is_last_pilot_repair

    require_pilot_host()
    if not isinstance(report, str) or len(report) > 4096:
        raise ValueError("只读审查回执格式无效")
    parse_unique_json(report)
    parsed = _Report.model_validate_json(report)
    if PilotReviewRun.model_validate(parsed.model_dump(exclude={"status", "summary"})) != run:
        raise ValueError("只读审查回执与原调用不一致")
    # 先拒绝矛盾的混合标记，避免误报 passed 后被转成可续审的技术缺证。
    if (parsed.status != "blocked" or not parsed.summary.startswith(_MIXED_PREFIX)) and re.search(
        r"(?:^|\|\s*)mixed\s*\||mixed\s*\|\s*\[", parsed.summary, re.IGNORECASE
    ):
        raise ValueError("混合审查必须以受阻状态逐项回传")
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        _, reported = _verify_stage(db, run, "started")
        incomplete = False
        try:
            verify_review_coverage(db, run, parsed.status, parsed.summary)
        except AcceptanceCoverageError:
            if parsed.status != "passed":
                raise
            incomplete = True
            parsed = parsed.model_copy(
                update={"status": "blocked", "summary": "evidence_unavailable"}
            )
        reason = (
            parsed.summary
            if parsed.status == "blocked" and parsed.summary in _RECOVERY_STEPS
            else None
        )
        defect = _defect_from_report(parsed, reported)
        detail = None
        if parsed.status == "blocked":
            mapping = {}
            if " | " in parsed.summary:
                test = _read_run(db, run.task_id)
                if test is None or test.run.call_id != run.test_call_id:
                    raise TaskConflictError("缺少原审查对应的独测记录")
                mapping = _bindings(db, run.task_id, test.run.check_ids)
            if parsed.summary.startswith(_MIXED_PREFIX):
                detail = _mixed_detail(parsed.summary, tuple(mapping), reported).model_dump_json()
            else:
                detail = describe_block(
                    parsed.summary, reason, mapping, incomplete=incomplete
                ).model_dump_json()
        _ensure_review_history(db)
        db.execute(
            "UPDATE pilot_audit_history SET state=?, defect=?, block_reason=?, block_detail=? "
            "WHERE call_id=?",
            (
                parsed.status,
                defect.model_dump_json() if defect else None,
                reason,
                detail,
                run.call_id,
            ),
        )
        snapshot = _get_review(db, run.task_id, call_id=run.call_id)
        assert snapshot is not None
        exhausted = defect is not None and is_last_pilot_repair(
            db,
            developer.PilotDeveloperRun(task_id=run.task_id, call_id=run.developer_call_id),
        )
    log_pilot_stage(f"pilot.audit.{parsed.status}", request_id=run.task_id)
    if exhausted:
        log_pilot_stage("pilot.repair.exhausted", request_id=run.task_id)
    return snapshot


def _mixed_detail(
    summary: str, criteria: tuple[str, ...], paths: tuple[str, ...]
) -> ReviewBlockDetail:
    items = _MIXED_ITEMS.validate_python(parse_unique_json(summary.removeprefix(_MIXED_PREFIX)))
    detail = ReviewBlockDetail(category="mixed", mixed=items)
    mixed_review_defect(detail, criteria, paths)
    return detail


def mixed_review_defect(
    detail: ReviewBlockDetail, criteria: tuple[str, ...], paths: tuple[str, ...]
) -> PilotAuditDefect:
    """签收和人工核对共用定位校验，不能据此将受阻审查改判为缺陷。"""
    items = detail.mixed
    if detail.category != "mixed" or tuple(item.criterion for item in items) != criteria:
        raise ValueError("混合审查须按原顺序覆盖全部验收项")
    # 同一缺陷可影响多项验收。只对送入缺陷校验的定位去重，保留各项原结论。
    first, *rest = dict.fromkeys(
        _AuditItem(path=item.path, summary=item.summary)
        for item in items
        if item.path and item.summary
    )
    defect = PilotAuditDefect(path=first.path, summary=first.summary, additional=tuple(rest))
    if not _is_valid_defect(defect, paths):
        raise ValueError("混合审查缺陷不完整或路径不在受审候选范围内")
    return defect


def _defect_from_report(report: _Report, paths: tuple[str, ...]) -> PilotAuditDefect | None:
    if report.status != "defects" or not report.summary.isprintable():
        return None
    if report.summary.startswith("["):
        try:
            first, *rest = _AUDIT_ITEMS.validate_python(parse_unique_json(report.summary))
        except ValueError:
            return None
        defect = PilotAuditDefect(path=first.path, summary=first.summary, additional=tuple(rest))
    else:
        path, _, summary = report.summary.partition(" | ")
        defect = PilotAuditDefect(path=path, summary=summary)
    return defect if _is_valid_defect(defect, paths) else None


def _is_valid_defect(defect: PilotAuditDefect, paths: tuple[str, ...]) -> bool:
    items = defect.items
    if len(set(items)) != len(items):
        return False
    for item in items:
        text = f"{item.path} | {item.summary}"
        normalized = unicodedata.normalize("NFKC", text)
        if (
            item.path not in paths
            or not item.summary
            or item.summary.strip() != item.summary
            or " | " in item.summary
            or not text.isprintable()
            or redact_source(normalized) != normalized
            or TRUNCATION_MARKER.search(item.summary)
            or _UNSAFE_SUMMARY.search(normalized)
        ):
            return False
    return len(defect.diagnosis) <= 512


def require_pilot_audit_defect(
    db: sqlite3.Connection, test_run: PilotTesterRun, review_run: PilotReviewRun
) -> PilotAuditDefect:
    """校验原审查回执与独测、候选和当前写入授权一致。"""
    stored = _get_review(db, test_run.task_id, call_id=review_run.call_id)
    if (
        stored is None
        or stored.run != review_run
        or stored.state != "defects"
        or stored.defect is None
        or review_run.test_call_id != test_run.call_id
        or review_run.developer_call_id != test_run.developer_call_id
        or review_run.candidate_tree != test_run.candidate_tree
    ):
        raise TaskConflictError("返修须有同轮已核实且可定位的只读审查缺陷")
    _, reported = _verify_candidate(db, review_run)
    review_supplements(db, review_run)
    if not _is_valid_defect(stored.defect, reported):
        raise TaskConflictError("审查缺陷不完整或路径不在受审候选范围内")
    return stored.defect


def verify_review_before_delivery(
    db: sqlite3.Connection, developer_run: developer.PilotDeveloperRun
) -> None:
    """已进入 Pilot 审查的任务须有受测候选对应的通过回执。"""
    review = _get_review(db, developer_run.task_id)
    if review is None:
        from .pilot_submissions import requires_targets

        if (
            requires_targets(db, developer_run.task_id)
            or table_exists(db, "pilot_audit_requirements")
            and db.execute(
                "SELECT 1 FROM pilot_audit_requirements WHERE task_id=?", (developer_run.task_id,)
            ).fetchone()
            is not None
        ):
            raise TaskConflictError("工作流交付须有当前候选的只读审查通过回执")
        return
    if review.state != "passed" or review.run.developer_call_id != developer_run.call_id:
        raise TaskConflictError("须有原候选的独立只读审查通过回执")
    test = _read_run(db, developer_run.task_id)
    if (
        test is None
        or test.state != "passed"
        or test.run.call_id != review.run.test_call_id
        or test.run.candidate_tree != review.run.candidate_tree
    ):
        raise TaskConflictError("只读审查与交付候选不一致")
    require_page_evidence(db, test.run)
    review_supplements(db, review.run)
