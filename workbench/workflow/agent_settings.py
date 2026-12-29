"""保存角色偏好并为首次提交冻结一份独立的运行设置。"""

import sqlite3
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from backend.config import REASONING_EFFORTS, get_development_settings
from backend.config.settings import CodexModel

from .task_store import TaskConflictError, _check_request_id, lock_task_store, read_task_store

type RoleId = Literal["pilot", "pilot_manager", "pilot_developer", "pilot_tester", "pilot_reviewer"]
type RoleEffort = Literal["low", "medium", "high"]

ROLE_IDS: tuple[RoleId, ...] = (
    "pilot",
    "pilot_manager",
    "pilot_developer",
    "pilot_tester",
    "pilot_reviewer",
)
MAX_REVISION = 2**53 - 1
_CONFIG = ConfigDict(frozen=True, strict=True, extra="forbid", hide_input_in_errors=True)


class RoleSettings(BaseModel):
    """保存指定档位及校验它时的模型。"""

    model_config = _CONFIG
    effort: RoleEffort | None = None
    model: CodexModel | None = None

    @model_validator(mode="after")
    def _check_model_binding(self) -> Self:
        if (self.effort is None) != (self.model is None):
            raise ValueError("指定推理档位须绑定已经核实的模型")
        return self


class TaskAgentSettings(BaseModel):
    """固定版本的角色配置。历史任务可以没有快照。"""

    model_config = _CONFIG
    revision: int = Field(ge=0, le=MAX_REVISION)
    roles: dict[RoleId, RoleSettings] = Field(repr=False)

    @field_validator("roles")
    @classmethod
    def _check_roles(cls, value: dict[RoleId, RoleSettings]) -> dict[RoleId, RoleSettings]:
        if value.keys() == set(ROLE_IDS) - {"pilot_reviewer"}:
            return {**value, "pilot_reviewer": RoleSettings()}
        if set(value) != set(ROLE_IDS):
            raise ValueError("角色配置清单不完整")
        return value

    def for_role(self, role: RoleId) -> RoleSettings:
        return self.roles[role]


def _table_exists(db: sqlite3.Connection, name: str) -> bool:
    return (
        db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (name,)).fetchone()
        is not None
    )


def _current(db: sqlite3.Connection | None) -> TaskAgentSettings:
    if db is not None and _table_exists(db, "agent_settings"):
        row = db.execute("SELECT snapshot FROM agent_settings WHERE singleton=1").fetchone()
        if row is not None:
            return TaskAgentSettings.model_validate_json(row[0])
    return TaskAgentSettings(revision=0, roles={role: RoleSettings() for role in ROLE_IDS})


def read_agent_settings() -> TaskAgentSettings:
    """只读取当前设置，无数据库时不主动创建持久化状态。"""
    with read_task_store() as db:
        return _current(db)


def save_agent_settings(
    role: RoleId, settings: RoleSettings, *, revision: int
) -> TaskAgentSettings:
    """在事务内核对版本，避免覆盖并发保存的角色设置。"""
    with lock_task_store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        previous = _current(db)
        if previous.revision != revision:
            raise TaskConflictError("角色配置版本已变化")
        if previous.for_role(role) == settings:
            return previous
        if previous.revision == MAX_REVISION:
            raise TaskConflictError("角色配置版本已达上限")
        updated = TaskAgentSettings(
            revision=previous.revision + 1, roles=previous.roles | {role: settings}
        )
        db.execute(
            """CREATE TABLE IF NOT EXISTS agent_settings (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1), snapshot TEXT NOT NULL
            ) STRICT"""
        )
        db.execute(
            "INSERT INTO agent_settings VALUES (1, ?) "
            "ON CONFLICT(singleton) DO UPDATE SET snapshot=excluded.snapshot",
            (updated.model_dump_json(),),
        )
    return updated


def verify_agent_settings(snapshot: TaskAgentSettings) -> None:
    """首次登记前核实保存的显式配置，调用方不能持有任务库写锁。"""
    from workbench.models.codex_catalog import require_agent_effort

    maximum = REASONING_EFFORTS.index(get_development_settings().reasoning.maximum)
    for role, settings in snapshot.roles.items():
        if settings.effort is None or settings.model is None:
            continue
        if REASONING_EFFORTS.index(settings.effort) > maximum:
            raise TaskConflictError(f"{role} 保存的推理档位超过当前上限，请重新设置或恢复默认。")
        try:
            require_agent_effort(role, settings.model, settings.effort)
        except ValueError as error:
            raise ValueError(f"{role} 推理设置不可用。{error}。请重新设置或恢复默认。") from None


def freeze_task_agent_settings(
    db: sqlite3.Connection, task_id: str, *, verified_snapshot: TaskAgentSettings
) -> None:
    """在首次登记事务内比较全量设置，仅冻结已在锁外核实的版本。"""
    if _current(db) != verified_snapshot:
        raise TaskConflictError("角色配置在提交期间已变化，请检查后使用原提交编号再试。")
    db.execute(
        """CREATE TABLE IF NOT EXISTS pilot_agent_settings (
            task_id TEXT PRIMARY KEY NOT NULL REFERENCES pilot_submissions(task_id),
            snapshot TEXT NOT NULL
        ) STRICT"""
    )
    db.execute(
        "INSERT INTO pilot_agent_settings VALUES (?, ?)",
        (task_id, verified_snapshot.model_dump_json()),
    )


def get_task_agent_settings(task_id: str) -> TaskAgentSettings | None:
    """仅原可信宿主可使用本任务已冻结的配置，缺失时沿用原默认。"""
    from .pilot_submissions import get_pilot_owner, require_pilot_host

    _check_request_id(task_id)
    require_pilot_host()
    with read_task_store() as db:
        if db is None or not _table_exists(db, "pilot_agent_settings"):
            return None
        row = db.execute(
            "SELECT submission.owner, settings.snapshot FROM pilot_agent_settings AS settings "
            "JOIN pilot_submissions AS submission USING (task_id) WHERE settings.task_id=?",
            (task_id,),
        ).fetchone()
        if row is None:
            return None
        if row[0] != get_pilot_owner():
            raise PermissionError("无法核实原 Pilot 任务归属")
        return TaskAgentSettings.model_validate_json(row[1])
