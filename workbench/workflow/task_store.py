"""本机可信宿主的任务快照。只共享活动连接，不共享请求或角色状态。"""

import hashlib
import json
import os
import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from typing import Literal, Self
from uuid import NAMESPACE_URL, uuid5

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from workbench.agents import ROLE_REGISTRY, Role
from workbench.workflow.intent.intent_recognition import IntentDecision, Target
from workbench.workflow.intent.task_state import TaskCancelledError, TaskPersistenceError, TaskState

from .chat_request import ChatMessage, ChatRequest
from .delivery import DeliveryReceipt, delivery_gap

TASK_ID_PATTERN = r"[0-9a-f]{32}"
_SNAPSHOT_VERSION = 1
_lock = RLock()
_connection: sqlite3.Connection | None = None
_users = 0


class TaskConflictError(RuntimeError):
    """编号冲突、重复确认或过期版本，不能据此启动调用。"""


class MissingDispatchHistoryError(ValueError):
    """无版本快照缺少调用历史，不能补造空历史或据此恢复。"""


type DecisionAction = Literal["confirm", "supplement", "cancel"]

_REPAIR_SUMMARY = "修复工作台前端开工签收能力缺口"


class RepairOrigin(BaseModel):
    """关联任务固定绑定已经核实的案例及原开发任务版本。"""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid", hide_input_in_errors=True)
    request_id: str = Field(pattern=f"^{TASK_ID_PATTERN}$")
    revision: int = Field(ge=1, le=2**53 - 1)
    case_id: str = Field(pattern=f"^{TASK_ID_PATTERN}$")
    case_version: str = Field(pattern=r"^[0-9a-f]{64}$")
    scope: Literal["frontend_preflight"]


def _repair_target() -> Target:
    role = Role.BACKEND_DEVELOPER
    return Target(role=role.value, capability=ROLE_REGISTRY[role].capability, optional=False)


class DecisionRecord(BaseModel):
    """记录操作所针对的版本，不持有可重用的授权或用户正文。"""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid", hide_input_in_errors=True)
    action: DecisionAction
    expected_revision: int = Field(ge=1)
    timestamp: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))
    authorized: bool = False


class ExecutionHandoff(BaseModel):
    """受理时写入原任务，执行宿主按同一版本领取一次。"""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid", hide_input_in_errors=True)
    accepted_revision: int = Field(ge=2)
    accepted_at: AwareDatetime
    authorized: bool
    claimed_at: AwareDatetime | None = None
    deferred: bool = False


class DevelopmentTask(BaseModel):
    """仅供可信宿主核对，包含原话和完整回执，禁止直接发送至日志或监测接口。"""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid", hide_input_in_errors=True)
    schema_version: int = _SNAPSHOT_VERSION
    request_id: str = Field(pattern=f"^{TASK_ID_PATTERN}$")
    revision: int = Field(default=0, ge=0)
    request: ChatRequest
    source: Literal["manual", "chat"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    is_evaluation: bool = False
    clarifications: tuple[ChatMessage, ...] = ()
    pending_clarification: str | None = Field(default=None, min_length=1, max_length=4096)
    timeline: tuple[DecisionRecord, ...] = ()
    state: TaskState = Field(default_factory=lambda: TaskState(dispatch_runs=()))
    delivery: DeliveryReceipt | None = None
    repair_origin: RepairOrigin | None = Field(default=None, exclude_if=lambda value: value is None)
    execution_handoff: ExecutionHandoff | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @field_validator("schema_version")
    @classmethod
    def _check_schema_version(cls, value: int) -> int:
        if value != _SNAPSHOT_VERSION:
            raise ValueError("不支持该开发任务快照版本")
        return value

    @property
    def summary(self) -> str | None:
        """只返回已保存的意图摘要。缺失时不使用整条输入替代。"""
        if self.state.decision and self.state.decision.summary.strip():
            return self.state.decision.summary
        return None

    @model_validator(mode="after")
    def validate_delivery(self) -> Self:
        if self.delivery is not None and (
            self.is_evaluation
            or self.delivery.revision + 1 != self.revision
            or delivery_gap(self.state) is not None
            or tuple(sorted(self.delivery.checked_ids)) != tuple(sorted(self.state.completed_ids))
        ):
            raise ValueError("交付确认与任务版本、计划或回执不符")
        return self

    @model_validator(mode="after")
    def validate_repair_origin(self) -> Self:
        origin = self.repair_origin
        if origin is not None and (
            self.request_id != repair_task_id(origin.request_id)
            or self.request_id == origin.request_id
            or self.source != "manual"
            or self.is_evaluation
            or self.request.history
            or self.request.session_id is not None
            or not self.state.decision
            or self.state.decision.targets != [_repair_target()]
        ):
            raise ValueError("关联修复范围、来源或角色无效")
        return self

    @model_validator(mode="after")
    def validate_handoff(self) -> Self:
        handoff = self.execution_handoff
        if handoff is None:
            return self
        latest = next((item for item in reversed(self.timeline) if item.action == "confirm"), None)
        if (
            latest is None
            or latest.expected_revision + 1 != handoff.accepted_revision
            or latest.timestamp != handoff.accepted_at
            or latest.authorized != handoff.authorized
            or self.revision < handoff.accepted_revision
            or (handoff.deferred and self.revision <= handoff.accepted_revision)
            or (
                handoff.claimed_at is not None
                and (
                    self.revision <= handoff.accepted_revision
                    or handoff.claimed_at < handoff.accepted_at
                )
            )
        ):
            raise ValueError("执行接手凭据与确认版本不符")
        return self


def _get_task_path() -> Path:
    root = os.path.normcase(str(Path(__file__).resolve().parents[2]))
    workspace = hashlib.sha256(root.encode("utf-8")).hexdigest()
    return Path.home() / ".jobpilot" / "tasks" / f"{workspace}.sqlite3"


def _check_task_path(path: Path) -> None:
    if path.parent.is_symlink() or path.parent.is_junction() or path.is_symlink():
        raise OSError("开发任务库不能使用链接")
    if path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
        raise OSError("开发任务库需要独立文件")


def _connect() -> sqlite3.Connection:
    path = _get_task_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check_task_path(path)
    db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    try:
        db.execute("PRAGMA synchronous = FULL")
        db.execute("PRAGMA foreign_keys = ON")
        if db.execute("PRAGMA foreign_keys").fetchone() != (1,):
            raise sqlite3.DatabaseError("开发任务库需要外键支持")
        db.execute(
            """CREATE TABLE IF NOT EXISTS tasks (
                request_id TEXT PRIMARY KEY, revision INTEGER NOT NULL,
                snapshot TEXT NOT NULL, digest BLOB NOT NULL
            ) STRICT"""
        )
        return db
    except BaseException:
        db.close()
        raise


@contextmanager
def open_task_store() -> Iterator[sqlite3.Connection]:
    """仅在读写快照时加锁，角色调用期间不持有事务。"""
    global _connection, _users
    with _lock:
        if _connection is None:
            _connection = _connect()
        db = _connection
        _users += 1
    try:
        yield db
    finally:
        with _lock:
            _users -= 1
            if not _users:
                _connection = None
                db.close()


@contextmanager
def lock_task_store() -> Iterator[sqlite3.Connection]:
    """串行访问共享连接。锁只覆盖数据库操作，不跨越任何模型调用。"""
    with open_task_store() as db, _lock:
        yield db


def _check_request_id(request_id: str) -> None:
    if not isinstance(request_id, str) or not re.fullmatch(TASK_ID_PATTERN, request_id):
        raise ValueError("需要完整的开发任务编号")


def _fetch_task(db: sqlite3.Connection, request_id: str) -> tuple[int, str, bytes] | None:
    row: tuple[int, str, bytes] | None = db.execute(
        "SELECT revision, snapshot, digest FROM tasks WHERE request_id = ?", (request_id,)
    ).fetchone()
    return row


def get_development_task(request_id: str) -> DevelopmentTask | None:
    """按完整编号读取。不存在返回 None，存储或快照损坏抛错，绝不回放日志。"""
    _check_request_id(request_id)
    with lock_task_store() as db:
        row = _fetch_task(db, request_id)
    return _decode_task(request_id, *row) if row else None


@contextmanager
def read_task_store() -> Iterator[sqlite3.Connection | None]:
    """统计和调用守卫只读已有任务，禁止创建目录、数据库或表。"""
    with _lock:
        if _connection is not None:
            yield _connection
            return
        path = _get_task_path()
        _check_task_path(path)
        if not path.exists():
            yield None
            return
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            yield db


def read_task_snapshot(request_id: str) -> DevelopmentTask | None:
    _check_request_id(request_id)
    with read_task_store() as db:
        row = _fetch_task(db, request_id) if db is not None else None
    return _decode_task(request_id, *row) if row else None


def repair_task_id(request_id: str) -> str:
    """同一原任务始终指向同一关联编号。"""
    _check_request_id(request_id)
    return uuid5(NAMESPACE_URL, f"jobpilot.local/workbench/repair/{request_id}").hex


def read_repair_task(request_id: str) -> DevelopmentTask | None:
    task = read_task_snapshot(repair_task_id(request_id))
    if task is not None and (not task.repair_origin or task.repair_origin.request_id != request_id):
        raise ValueError("关联修复编号与来源不符")
    return task


def validate_repair_source(task: DevelopmentTask, origin: RepairOrigin) -> None:
    """复核原任务版本，限定到宿主确认的前端开工签收缺口。"""
    state = task.state
    plan = state.breakdown
    if (
        task.request_id != origin.request_id
        or task.revision != origin.revision
        or task.source not in ("manual", "chat")
        or task.is_evaluation
        or task.repair_origin is not None
        or state.status != "blocked"
        or state.stop_reason != "preflight_unsupported"
        or not plan
        or not any(
            plan.tasks[number - 1].role is Role.FRONTEND_DEVELOPER
            and state.requires_preflight(number)
            for number in plan.developer_ids[len(state.reports) :]
        )
    ):
        raise TaskConflictError("原任务版本、状态或待签收的前端开发项不符")


def reserve_repair_task(origin: RepairOrigin, text: str) -> tuple[DevelopmentTask, bool]:
    """在同一事务中复核来源并保留唯一待定稿任务。"""
    from workbench.models.codex_workspace import CHILD_MARKER

    if CHILD_MARKER in os.environ:
        raise TaskConflictError("子角色不能创建关联修复任务")
    if not text.strip():
        raise ValueError("修复范围不能为空")
    request_id = repair_task_id(origin.request_id)
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        source = _fetch_task(db, origin.request_id)
        if source is None:
            raise TaskConflictError("原任务不存在")
        validate_repair_source(_decode_task(origin.request_id, *source), origin)
        if row := _fetch_task(db, request_id):
            existing = _decode_task(request_id, *row)
            if existing.repair_origin != origin:
                raise TaskConflictError("原任务已有不同来源版本的关联修复任务")
            return existing, False
        session = TaskSession(
            DevelopmentTask(
                request_id=request_id,
                request=ChatRequest(text=text),
                source="manual",
                repair_origin=origin,
                state=TaskState(
                    dispatch_runs=(),
                    decision=IntentDecision(
                        intent="execution", summary=_REPAIR_SUMMARY, targets=[_repair_target()]
                    ),
                ),
            )
        )
        session.save()
        return session.task, True


def read_task_snapshots() -> Iterator[DevelopmentTask | None]:
    """按创建倒序只读全量快照。坏行逐条返回 None，数据库故障仍向上报告。"""
    for snapshot in read_classified_task_snapshots():
        yield snapshot if isinstance(snapshot, DevelopmentTask) else None


def read_classified_task_snapshots(
    *, limit: int | None = None
) -> Iterator[DevelopmentTask | Literal["legacy_missing_dispatch"] | None]:
    """统计可识别的旧格式缺项。其它无法读取的快照仍返回 None。"""
    if limit is not None and (type(limit) is not int or limit < 1):
        raise ValueError("记录上限必须是正整数")
    with read_task_store() as db:
        if db is None:
            return
        # 在锁外逐条解码，单行 UTF-8 损坏也不阻止其他任务读取。
        rows = db.execute(
            "SELECT CAST(request_id AS BLOB), revision, CAST(snapshot AS BLOB), digest "
            "FROM tasks ORDER BY rowid DESC LIMIT ?",
            (limit if limit is not None else -1,),
        ).fetchall()
    for key, revision, snapshot, digest in rows:
        try:
            yield _decode_task(key.decode(), revision, snapshot.decode(), digest)
        except MissingDispatchHistoryError:
            yield "legacy_missing_dispatch"
        except (ValueError, RecursionError):
            yield None


def _decode_task(request_id: str, revision: int, snapshot: str, digest: bytes) -> DevelopmentTask:
    # 防止损坏的快照恰好仍可解析（如缺失回执列表而退回空默认值）。
    if hashlib.sha256(snapshot.encode()).digest() != digest:
        raise ValueError("开发任务快照校验失败")
    try:
        task = DevelopmentTask.model_validate_json(snapshot)
    except ValidationError as error:
        # 只分类已核对的缺项。当前版本、摘要损坏、索引不符仍走原错误路径。
        if any(
            issue["loc"] == ("state", "dispatch_runs") and issue["type"] == "missing"
            for issue in error.errors(include_input=False, include_context=False, include_url=False)
        ):
            data = json.loads(snapshot)
            if (
                "schema_version" not in data
                and data.get("request_id") == request_id
                and type(data.get("revision")) is int
                and data["revision"] == revision >= 1
            ):
                raise MissingDispatchHistoryError("无版本任务快照缺少调用记录") from None
        raise
    # 新建任务可以使用默认值，持久化必须包含写入时的完整任务及进度。
    records = (task, task.state, task.state.decision, *task.timeline, task.delivery)
    for record in records:
        if record is None:
            continue
        fields = record.model_fields_set
        if record is task:
            # 旧快照可以缺少格式标记和来源。普通任务没有关联修复元数据。
            fields = fields | {"schema_version", "source", "repair_origin", "execution_handoff"}
        elif record is task.state:
            # 增加计划返工之前的快照没有返工记录。
            fields = fields | {"plan_rework"}
        if fields != type(record).model_fields.keys():
            raise ValueError("开发任务快照字段不完整")
    if "history" not in task.request.model_fields_set:
        raise ValueError("开发任务快照缺少请求上下文")
    if task.request_id != request_id or task.revision != revision or task.revision < 1:
        raise ValueError("开发任务快照与索引不符")
    return task


def read_task_summaries() -> tuple[dict[str, str], int]:
    """批量核对近期快照。个别损坏不影响其余摘要，存储故障仍向调用方报告。"""
    with read_task_store() as db:
        if db is None:
            return {}, 0
        rows = db.execute(
            "SELECT request_id, revision, snapshot, digest FROM tasks "
            "ORDER BY rowid DESC LIMIT 4000"
        ).fetchall()
    summaries = {}
    skipped = 0
    for request_id, revision, snapshot, digest in rows:
        try:
            summary = _decode_task(request_id, revision, snapshot, digest).summary
        except ValueError:
            skipped += 1
            continue
        if summary:
            summaries[request_id] = summary
    return summaries, skipped


def list_development_task_ids() -> tuple[str, ...]:
    """按创建时间从新到旧枚举编号，日志过期后仍可定位原任务。"""
    with read_task_store() as db:
        if db is None:
            return ()
        return tuple(
            row[0] for row in db.execute("SELECT request_id FROM tasks ORDER BY rowid DESC")
        )


class TaskSession:
    """在一个请求内推进版本。每次调用前必须先提交独占该步骤的记录。"""

    def __init__(self, task: DevelopmentTask) -> None:
        self.task = task

    @property
    def request_id(self) -> str:
        return self.task.request_id

    @property
    def state(self) -> TaskState:
        return self.task.state

    @property
    def is_evaluation(self) -> bool:
        return self.task.is_evaluation

    @property
    def has_execution_handoff(self) -> bool:
        return self.task.execution_handoff is not None

    def claim(
        self,
        expected_revision: int,
        clarification: str | None,
        *,
        record: DecisionRecord | None = None,
    ) -> None:
        """先核对暂停位置与版本，再原子接收仅针对该问题的补充。"""
        if type(expected_revision) is not int or self.task.revision != expected_revision:
            raise TaskConflictError("任务版本已变化")
        if self.state.needs_intervention:
            raise TaskConflictError("已达三轮修复上限，不能重新授权自动执行")
        messages = self.task.clarifications
        if self.state.status == "waiting_confirmation" and self.state.breakdown is None:
            if self.task.pending_clarification is not None:
                if clarification is not None:
                    raise TaskConflictError("不能覆盖当前版本的补充说明")
                clarification = self.task.pending_clarification
            if (
                not self.state.question
                or not isinstance(clarification, str)
                or not clarification.strip()
            ):
                raise TaskConflictError("请先答复当前问题")
            messages += (
                ChatMessage(role="assistant", content=self.state.question),
                ChatMessage(role="user", content=clarification),
            )
        elif (
            self.state.status not in ("ready", "waiting_confirmation") or clarification is not None
        ):
            raise TaskConflictError("任务不在可恢复位置")
        self._write(
            self.state.model_copy(update={"status": "ready", "question": None}),
            messages,
            record,
            execution_handoff=(
                ExecutionHandoff(
                    accepted_revision=expected_revision + 1,
                    accepted_at=record.timestamp,
                    authorized=record.authorized,
                )
                if record
                else None
            ),
        )

    def claim_execution(self, accepted_revision: int) -> None:
        handoff = self.task.execution_handoff
        if (
            self.task.revision != accepted_revision
            or self.state.status != "ready"
            or handoff is None
            or handoff.accepted_revision != accepted_revision
            or handoff.claimed_at is not None
        ):
            raise TaskConflictError("执行接手已领取、取消或版本过期")
        claimed = handoff.model_copy(
            update={"claimed_at": max(datetime.now(UTC), handoff.accepted_at)}
        )
        self._write(self.state, self.task.clarifications, execution_handoff=claimed)

    def defer_execution(self) -> None:
        """终止本轮领取，保留经过核实的断点供再次确认。"""
        handoff = self.task.execution_handoff
        if self.state.status == "ready" and handoff is not None and not handoff.deferred:
            self._write(
                self.state,
                self.task.clarifications,
                execution_handoff=handoff.model_copy(update={"deferred": True}),
            )

    def apply_decision(self, record: DecisionRecord, clarification: str | None) -> None:
        """操作记录与状态共用一次条件写入，补充只暂存到当前问题。"""
        if self.task.revision != record.expected_revision:
            raise TaskConflictError("任务版本已变化")
        if record.action == "confirm":
            self.claim(record.expected_revision, clarification, record=record)
            return
        if record.action == "supplement":
            if (
                self.state.status != "waiting_confirmation"
                or self.state.breakdown
                or not clarification
            ):
                raise TaskConflictError("当前位置不能补充说明")
            pending = self.task.pending_clarification
            answer = f"{pending}\n{clarification}" if pending else clarification
            if len(answer) > 4096:
                raise TaskConflictError("当前问题的补充说明已超过限额")
            self._write(self.state, self.task.clarifications, record, answer)
            return
        if self.state.status not in ("ready", "waiting_confirmation", "unconfirmed"):
            raise TaskConflictError("任务已停止")
        status = "cancel_requested" if self.state.status == "unconfirmed" else "cancelled"
        self._write(
            self.state.model_copy(update={"status": status, "question": None}),
            self.task.clarifications,
            record,
            self.task.pending_clarification,
        )

    def save(self, **changes: object) -> None:
        try:
            try:
                self._write(self.state.model_copy(update=changes), self.task.clarifications)
            except TaskConflictError:
                self._check_cancellation(changes)
                raise
        except (OSError, ValueError, sqlite3.Error, TaskConflictError) as error:
            raise TaskPersistenceError("任务保存结果待核实") from error

    def _check_cancellation(self, changes: dict[str, object]) -> None:
        """只有紧随当前步骤的取消可接收该步骤的有效回执，绝不重放角色。"""
        current = get_development_task(self.request_id)
        if current is None or current.revision != self.task.revision + 1:
            return
        if current.state.status == "cancel_requested" and self.state.status == "unconfirmed":
            self.task = current
            if changes.get("interrupted_report") is not None:
                # 取消与追溯中断同时发生，不得遗失已返回的证据或确认未知结果。
                self._write(
                    self.state.model_copy(update={**changes, "status": "cancel_requested"}),
                    current.clarifications,
                )
            elif changes.get("status") != "unconfirmed":
                self._write(
                    self.state.model_copy(
                        update={**changes, "status": "cancelled", "question": None}
                    ),
                    current.clarifications,
                )
        elif current.state.status == "cancelled":
            self.task = current
        else:
            return
        raise TaskCancelledError("任务已取消，不再启动后续步骤")

    def confirm_delivery(self, receipt: DeliveryReceipt) -> None:
        """终态任务只允许追加一次入口确认，沿用原任务的乐观锁和快照校验。"""
        if any(
            run.phase == "review" and run.proof and run.proof.review_complete is not True
            for run in self.state.dispatch_runs
        ):
            raise ValueError("标准工具审查缺少完整范围证据")
        self._write(self.state, self.task.clarifications, delivery=receipt)

    def _write(
        self,
        state: TaskState,
        messages: tuple[ChatMessage, ...],
        record: DecisionRecord | None = None,
        pending: str | None = None,
        *,
        delivery: DeliveryReceipt | None = None,
        execution_handoff: ExecutionHandoff | None = None,
    ) -> None:
        if self.task.delivery is not None:
            raise TaskConflictError("原任务已确认交付")
        revision = self.task.revision
        updated = DevelopmentTask(
            schema_version=self.task.schema_version,
            request_id=self.request_id,
            revision=revision + 1,
            request=self.task.request,
            source=self.task.source,
            is_evaluation=self.task.is_evaluation,
            clarifications=messages,
            pending_clarification=pending,
            timeline=(*self.task.timeline, record) if record else self.task.timeline,
            state=state,
            delivery=delivery,
            repair_origin=self.task.repair_origin,
            execution_handoff=execution_handoff or self.task.execution_handoff,
        )
        snapshot = updated.model_dump_json(by_alias=True)
        # model_copy 不校验更新字段。写入前使用与重启读取完全相同的契约。
        checked = DevelopmentTask.model_validate_json(snapshot)
        digest = hashlib.sha256(snapshot.encode()).digest()
        with lock_task_store() as db:
            if revision == 0:
                change = db.execute(
                    "INSERT INTO tasks VALUES (?, ?, ?, ?) ON CONFLICT(request_id) DO NOTHING",
                    (self.request_id, checked.revision, snapshot, digest),
                )
            else:
                change = db.execute(
                    "UPDATE tasks SET revision = ?, snapshot = ?, digest = ? WHERE request_id = ? "
                    "AND revision = ? AND (json_type(snapshot, '$.schema_version') IS NULL OR "
                    "(json_type(snapshot, '$.schema_version') = 'integer' AND "
                    "json_extract(snapshot, '$.schema_version') = ?))",
                    (
                        checked.revision,
                        snapshot,
                        digest,
                        self.request_id,
                        revision,
                        _SNAPSHOT_VERSION,
                    ),
                )
            if change.rowcount != 1:
                raise TaskConflictError("任务版本已变化")
        self.task = checked


def check_cancellation(request_id: str, *, in_flight: bool = False) -> None:
    """核对原任务取消状态。在途角色尚未签收，工具边界只阻止继续，不代为收尾。"""
    try:
        task = read_task_snapshot(request_id)
    except (OSError, ValueError, sqlite3.Error):
        raise TaskPersistenceError("无法核实原任务是否已取消") from None
    if task and task.state.status in ("cancel_requested", "cancelled"):
        if (
            not in_flight
            and task.state.status == "cancel_requested"
            and task.state.stop_reason is None
        ):
            # 仅在两次已知调用之间执行。上一批已返回，目标尚未发送，按当前版本收尾。
            TaskSession(task).save(status="cancelled")
        raise TaskCancelledError("任务已取消，不再发送模型输入")
