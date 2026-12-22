"""可信宿主的会话原文、摘要来源和已确认的调用关系。无模型调用或执行权限。"""

import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from workbench.agents import Role
from workbench.workflow.chat_request import ContextId
from workbench.workflow.intent.task_state import TaskPersistenceError
from workbench.workflow.task_store import TASK_ID_PATTERN, TaskConflictError, lock_task_store

_CONFIG = ConfigDict(
    frozen=True,
    strict=True,
    extra="forbid",
    hide_input_in_errors=True,
    revalidate_instances="always",
)
_RequestId = Annotated[str, Field(pattern=f"^{TASK_ID_PATTERN}$")]
_Text = Annotated[str, Field(pattern=r"\S", repr=False)]
_identifiers = TypeAdapter(tuple[ContextId, ...], config=ConfigDict(hide_input_in_errors=True))
_request_id = TypeAdapter(_RequestId, config=_CONFIG)
_identifier = TypeAdapter(ContextId, config=_CONFIG)


class ContextMessage(BaseModel):
    """已获准留存的单条原文，保留空白，不接收系统指令、工具参数或额外元数据。"""

    model_config = _CONFIG
    request_id: _RequestId
    message_id: ContextId = Field(default_factory=lambda: uuid4().hex)
    role: Literal["user", "assistant"]
    content: _Text


class ContextSummary(BaseModel):
    """会话内不可覆盖的一个版本。父级仅指实际参与本次压缩的旧摘要。"""

    model_config = _CONFIG
    request_id: _RequestId
    summary_id: ContextId = Field(default_factory=lambda: uuid4().hex)
    version: int = Field(ge=1, le=2**63 - 1)
    content: _Text
    model: str = Field(pattern=r"\S")
    tokens_before: int = Field(ge=1, le=2**63 - 1)
    tokens_after: int = Field(ge=1, le=2**63 - 1)
    parent_summary_id: ContextId | None = None


class ContextUsage(BaseModel):
    """一次已确认使用摘要的调用。相同请求、阶段和角色可以有多个不同的调用编号。"""

    model_config = _CONFIG
    request_id: _RequestId
    call_id: ContextId
    role: Annotated[Role, Field(strict=False)] | Literal["classifier", "summarizer"]
    phase: Literal[
        "intent", "role", "document", "breakdown", "task", "test", "repair", "review", "summary"
    ]


@contextmanager
def _transaction(*, write: bool = False) -> Iterator[sqlite3.Connection]:
    """首次使用时原子建表。写锁覆盖版本检查和全部关系，退出事务后才报告成功。"""
    try:
        with lock_task_store() as db:
            if db.in_transaction:
                raise TaskConflictError("上下文存储不支持嵌套事务")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            with db:
                if version == 0:
                    schema = Path(__file__).with_name("context-schema.sql").read_text("utf-8")
                    db.executescript("BEGIN IMMEDIATE;\n" + schema)
                elif version != 1:
                    raise TaskPersistenceError("不支持该开发上下文库版本")
                elif write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
    except (OSError, sqlite3.Error) as error:
        if isinstance(error, sqlite3.IntegrityError) and error.sqlite_errorcode in (
            sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY,
            sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY,
            sqlite3.SQLITE_CONSTRAINT_UNIQUE,
        ):
            raise TaskConflictError("上下文编号重复、来源缺失或会话不匹配") from error
        raise TaskPersistenceError("无法确认开发上下文，须按编号核实，勿自动重试") from error


def _bind_request(db: sqlite3.Connection, session_id: str, request_id: str) -> None:
    db.execute(
        "INSERT INTO context_requests VALUES (?, ?) ON CONFLICT(request_id) DO NOTHING",
        (request_id, session_id),
    )


def _check_insert(cursor: sqlite3.Cursor, expected: int = 1) -> None:
    if cursor.rowcount != expected:
        raise TaskPersistenceError("上下文记录写入不完整")


def _validate_ids(values: Sequence[str]) -> tuple[str, ...]:
    ids = _identifiers.validate_python(values)
    if len(set(ids)) != len(ids):
        raise ValueError("不能重复关联同一条记录")
    return ids


def get_context_session_id(request_id: str) -> str | None:
    """仅供可信宿主按已有请求核对归属。缺少记录时不推测会话。"""
    request_id = _request_id.validate_python(request_id)
    with _transaction() as db:
        row = db.execute(
            "SELECT session_id FROM context_requests WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        return row[0] if row else None


class ContextStore(BaseModel):
    """只绑定宿主提供的会话编号。连接由任务库管理，实例不缓存任何会话内容。"""

    model_config = _CONFIG
    session_id: ContextId

    def save_messages(
        self, messages: Sequence[ContextMessage], *, before_commit: Callable[[], None] | None = None
    ) -> None:
        """按传入顺序追加原文。重复编号或中途失败时整批回滚。"""
        batch = tuple(ContextMessage.model_validate(item) for item in messages)
        if not batch:
            raise ValueError("需要提供原始消息")
        with _transaction(write=True) as db:
            for request_id in dict.fromkeys(item.request_id for item in batch):
                _bind_request(db, self.session_id, request_id)
            _check_insert(
                db.executemany(
                    """INSERT INTO context_messages
                       (session_id, message_id, request_id, role, content)
                       VALUES (?, ?, ?, ?, ?)""",
                    (
                        (self.session_id, m.message_id, m.request_id, m.role, m.content)
                        for m in batch
                    ),
                ),
                len(batch),
            )
            if before_commit is not None:
                before_commit()

    def save_summary(self, summary: ContextSummary, *, message_ids: Sequence[str] = ()) -> None:
        """只接受下一版本，来源必须有同会话原文或已存在的父摘要。"""
        summary = ContextSummary.model_validate(summary)
        ids = _validate_ids(message_ids)
        if not ids and not summary.parent_summary_id:
            raise ValueError("摘要缺少来源")
        if summary.parent_summary_id == summary.summary_id:
            raise ValueError("摘要不能引用自身")
        with _transaction(write=True) as db:
            latest = db.execute(
                "SELECT COALESCE(MAX(version), 0) FROM context_summaries WHERE session_id = ?",
                (self.session_id,),
            ).fetchone()[0]
            if summary.version != latest + 1:
                raise TaskConflictError("上下文摘要版本已变化或不连续")
            _bind_request(db, self.session_id, summary.request_id)
            _check_insert(
                db.execute(
                    """INSERT INTO context_summaries
                       (session_id, summary_id, request_id, version, content, model,
                        tokens_before, tokens_after, parent_summary_id)
                       VALUES (:session_id, :summary_id, :request_id, :version, :content, :model,
                               :tokens_before, :tokens_after, :parent_summary_id)""",
                    {"session_id": self.session_id, **summary.model_dump()},
                )
            )
            _check_insert(
                db.executemany(
                    "INSERT INTO context_sources VALUES (?, ?, ?)",
                    ((self.session_id, summary.summary_id, item) for item in ids),
                ),
                len(ids),
            )

    def record_usage(self, usage: ContextUsage, *, summary_ids: Sequence[str]) -> None:
        """由宿主在确认实际调用后写入一次。仅生成、准备发送或结果未核实时不得调用。"""
        usage = ContextUsage.model_validate(usage)
        ids = _validate_ids(summary_ids)
        if not ids:
            raise ValueError("需要实际使用的摘要编号")
        with _transaction(write=True) as db:
            _bind_request(db, self.session_id, usage.request_id)
            _check_insert(
                db.execute(
                    """INSERT INTO context_calls (session_id, call_id, request_id, role, phase)
                       VALUES (?, ?, ?, ?, ?)""",
                    (self.session_id, usage.call_id, usage.request_id, usage.role, usage.phase),
                )
            )
            _check_insert(
                db.executemany(
                    "INSERT INTO context_usages VALUES (?, ?, ?)",
                    ((self.session_id, usage.call_id, item) for item in ids),
                ),
                len(ids),
            )

    def _read[T: BaseModel](
        self, record: type[T], sql: str, *, record_id: str | None = None
    ) -> tuple[T, ...]:
        if record_id is not None:
            record_id = _identifier.validate_python(record_id)
        with _transaction() as db:
            cursor = db.cursor()
            cursor.row_factory = sqlite3.Row
            cursor.execute(sql, {"session": self.session_id, "id": record_id})
            rows = cursor.fetchall()
        return tuple(record.model_validate(dict(row)) for row in rows)

    def list_messages(self) -> tuple[ContextMessage, ...]:
        return self._read(
            ContextMessage,
            """SELECT message_id, request_id, role, content FROM context_messages
               WHERE session_id = :session ORDER BY sequence""",
        )

    def get_summary(self, summary_id: str | None = None) -> ContextSummary | None:
        """未指定编号时读取本会话最新版本。"""
        rows = self._read(
            ContextSummary,
            _SUMMARY_SELECT
            + (" AND summary_id = :id" if summary_id is not None else "")
            + " ORDER BY version DESC LIMIT 1",
            record_id=summary_id,
        )
        return rows[0] if rows else None

    def messages_for_summary(
        self, summary_id: str, *, include_parents: bool = True
    ) -> tuple[ContextMessage, ...]:
        """按写入顺序去重，默认沿父级回查。可单独核对每个版本的直接来源。"""
        if not include_parents:
            return self._read(
                ContextMessage,
                """SELECT message_id, request_id, role, content FROM context_messages
                   JOIN context_sources USING (session_id, message_id)
                   WHERE session_id = :session AND summary_id = :id ORDER BY sequence""",
                record_id=summary_id,
            )
        return self._read(
            ContextMessage,
            """WITH RECURSIVE lineage(id) AS (
                   SELECT summary_id FROM context_summaries
                   WHERE session_id = :session AND summary_id = :id
                   UNION
                   SELECT parent_summary_id FROM context_summaries JOIN lineage ON summary_id = id
                   WHERE session_id = :session AND parent_summary_id IS NOT NULL
               )
               SELECT message_id, request_id, role, content FROM context_messages
               WHERE session_id = :session AND message_id IN (
                   SELECT message_id FROM context_sources
                   WHERE session_id = :session AND summary_id IN lineage
               ) ORDER BY sequence""",
            record_id=summary_id,
        )

    def summaries_for_message(self, message_id: str) -> tuple[ContextSummary, ...]:
        """从原文找到直接生成的摘要及所有后继版本。"""
        return self._read(
            ContextSummary,
            """WITH RECURSIVE descendants(id) AS (
                   SELECT summary_id FROM context_sources
                   WHERE session_id = :session AND message_id = :id
                   UNION
                   SELECT summary_id FROM context_summaries
                   JOIN descendants ON parent_summary_id = id
                   WHERE session_id = :session
               ) """
            + _SUMMARY_SELECT
            + " AND summary_id IN descendants ORDER BY version",
            record_id=message_id,
        )

    def summaries_for_call(self, call_id: str) -> tuple[ContextSummary, ...]:
        return self._read(
            ContextSummary,
            _SUMMARY_SELECT
            + """ AND summary_id IN (
                SELECT summary_id FROM context_usages WHERE session_id = :session AND call_id = :id
            ) ORDER BY version""",
            record_id=call_id,
        )

    def usages_for_summary(self, summary_id: str) -> tuple[ContextUsage, ...]:
        return self._read(
            ContextUsage,
            """SELECT call_id, request_id, role, phase FROM context_calls
               WHERE session_id = :session AND call_id IN (
                   SELECT call_id FROM context_usages
                   WHERE session_id = :session AND summary_id = :id
               ) ORDER BY sequence""",
            record_id=summary_id,
        )

    def usages_for_request(self, request_id: str) -> tuple[ContextUsage, ...]:
        return self._read(
            ContextUsage,
            """SELECT call_id, request_id, role, phase FROM context_calls
               WHERE session_id = :session AND request_id = :id ORDER BY sequence""",
            record_id=_request_id.validate_python(request_id),
        )


_SUMMARY_SELECT = """SELECT summary_id, request_id, version, content, model, tokens_before,
                            tokens_after, parent_summary_id
                     FROM context_summaries WHERE session_id = :session"""
