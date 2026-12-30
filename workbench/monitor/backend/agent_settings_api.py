"""同源角色设置接口。配置读写不会启动 Agent 或修改仓库角色文件。"""

import logging
import sqlite3
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from backend.config.settings import CodexModel
from workbench.workflow.agent_settings import (
    MAX_REVISION,
    ROLE_IDS,
    RoleEffort,
    RoleId,
    RoleSettings,
    read_agent_settings,
    save_agent_settings,
)
from workbench.workflow.task_store import TaskConflictError

from .json_body import read_json_body

AGENT_SETTINGS_PATH = "/api/agent-settings"
_INVALID = "请核对角色、配置版本和推理档位。"
_DISABLED = "独立日志服务不访问角色配置。"
_logger = logging.getLogger("uvicorn.monitor")


class _Selection(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    role: RoleId
    revision: int = Field(ge=0, le=MAX_REVISION)
    effort: RoleEffort | None
    expected_model: CodexModel | None = None


class _Capabilities(BaseModel):
    model: str | None
    efforts: tuple[RoleEffort, ...]


class _AgentSettingsReply(BaseModel):
    revision: int
    capabilities: dict[RoleId, _Capabilities]
    roles: dict[RoleId, RoleSettings]


async def _read_selection(request: Request) -> _Selection:
    return await read_json_body(
        request,
        _Selection,
        max_bytes=32 * 1024,
        too_large="角色配置请求超过 32 KiB。",
        invalid=_INVALID,
    )


def _resolve(selection: _Selection | None = None) -> _AgentSettingsReply:
    from workbench.models.codex_catalog import agent_effort_options

    try:
        capabilities = {}
        for role in ROLE_IDS:
            model, efforts = agent_effort_options(role)
            capabilities[role] = _Capabilities.model_validate({"model": model, "efforts": efforts})
        if selection is None:
            snapshot = read_agent_settings()
        else:
            current = capabilities[selection.role]
            if selection.effort is not None:
                if current.model is None:
                    raise HTTPException(503, "无法核实模型支持的推理档位。")
                if selection.expected_model != current.model:
                    raise HTTPException(409, "角色模型已变化，请刷新后重新编辑。")
                if selection.effort not in current.efforts:
                    raise HTTPException(422, "所选推理档位不受当前模型支持。")
            try:
                settings = RoleSettings(
                    effort=selection.effort,
                    model=current.model if selection.effort is not None else None,
                )
            except ValidationError:
                raise HTTPException(422, _INVALID) from None
            snapshot = save_agent_settings(selection.role, settings, revision=selection.revision)
    except TaskConflictError:
        raise HTTPException(409, "角色配置已变更，请刷新后重新编辑。") from None
    except (OSError, ValueError, sqlite3.Error) as exc:
        _logger.error("角色配置不可用 | type=%s", type(exc).__name__)
        raise HTTPException(503, "无法核实角色配置，请刷新后重试。") from None
    return _AgentSettingsReply(
        revision=snapshot.revision, capabilities=capabilities, roles=snapshot.roles
    )


def create_agent_settings_router(*, enabled: bool) -> APIRouter:
    router = APIRouter()

    @router.get(AGENT_SETTINGS_PATH)
    def read_settings() -> _AgentSettingsReply:
        if not enabled:
            raise HTTPException(503, _DISABLED)
        return _resolve()

    @router.post(AGENT_SETTINGS_PATH)
    def save_settings(
        selection: Annotated[_Selection, Depends(_read_selection)],
    ) -> _AgentSettingsReply:
        if not enabled:
            raise HTTPException(503, _DISABLED)
        return _resolve(selection)

    return router
