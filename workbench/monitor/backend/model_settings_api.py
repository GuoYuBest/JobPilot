"""工作台模型选择。只读本机模型清单，不触发推理或调度。"""

import logging
from time import monotonic
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from backend.config import (
    AgentProvider,
    GemmaStages,
    ModelPreferences,
    ModelPreferencesConflictError,
    get_local_llm,
    read_model_preferences,
    save_model_preferences,
)
from backend.config.settings import LocalModel
from backend.llm import LlmUnavailableError, list_chat_models

from .json_body import read_json_body

MODEL_SETTINGS_PATH = "/api/model-settings"
_CONFLICT = "模型配置已变更，请刷新后重新选择。"
_logger = logging.getLogger("uvicorn.monitor")


class _Selection(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    agent_provider: AgentProvider
    assistant_model: LocalModel | None
    gemma_stages: GemmaStages
    revision: str = Field(pattern="^[0-9a-f]{64}$")


class _ModelSettings(ModelPreferences):
    models: list[LocalModel]
    ollama_available: bool


async def _read_selection(request: Request) -> _Selection:
    return await read_json_body(
        request,
        _Selection,
        max_bytes=4096,
        too_large="模型设置请求超过 4 KiB。",
        invalid="请核对模型选择和配置版本。",
    )


def _changed_models(current: ModelPreferences, selection: _Selection) -> set[str | None]:
    """只核实新勾选项及仍勾选但有效型号变化的项，允许离线减少选择。"""
    models = set()
    for stage, enabled in selection.gemma_stages:
        if not enabled:
            continue
        override = current.summary_override if stage == "i" else current.retrieval_override
        model = override or selection.assistant_model
        if not getattr(current.gemma_stages, stage) or model != (
            override or current.assistant_model
        ):
            models.add(model)
    return models


def _resolve_settings(selection: _Selection | None = None) -> _ModelSettings:
    started = monotonic()
    try:
        current = read_model_preferences()
        if selection is not None and selection.revision != current.revision:
            raise HTTPException(409, _CONFLICT)
        try:
            models = list_chat_models()
            is_available = True
        except LlmUnavailableError:
            models = []
            is_available = False
        settings = _ModelSettings(**dict(current), models=models, ollama_available=is_available)
        if selection is None:
            return settings
        is_new_assistant = selection.assistant_model != current.assistant_model
        is_new_gemma = selection.agent_provider == "gemma" and current.agent_provider != "gemma"
        changed_models = _changed_models(current, selection)
        if is_new_assistant and selection.assistant_model is None:
            raise HTTPException(422, "请选择本机辅助模型。")
        if not is_available and (is_new_assistant or is_new_gemma or changed_models):
            raise HTTPException(503, "无法核实本机模型清单，请检查 Ollama。")
        if is_new_assistant and selection.assistant_model not in models:
            raise HTTPException(422, "所选辅助模型不在本机对话模型清单中。")
        if is_new_gemma and current.gemma_model not in models:
            raise HTTPException(422, "配置的 Gemma 不在本机对话模型清单中。")
        for model in changed_models:
            try:
                get_local_llm().model_copy(update={"model": model}).require_gemma()
            except ValueError:
                raise HTTPException(422, "所选辅助环节需要本机 Gemma 模型。") from None
            if model not in models:
                raise HTTPException(422, "辅助环节使用的 Gemma 不在本机对话模型清单中。")
        if monotonic() - started >= 10:
            raise HTTPException(503, "核对设置超时，未保存。请刷新后重试。")
        saved = save_model_preferences(
            agent_provider=selection.agent_provider,
            assistant_model=selection.assistant_model,
            gemma_stages=selection.gemma_stages,
            revision=selection.revision,
        )
        return settings.model_copy(update=dict(saved))
    except ModelPreferencesConflictError:
        raise HTTPException(409, _CONFLICT) from None
    except (OSError, ValueError) as error:
        _logger.error("模型配置不可用 | type=%s", type(error).__name__)
        raise HTTPException(503, "无法核实模型配置，请刷新后检查本机设置。") from None


def create_model_settings_router() -> APIRouter:
    router = APIRouter()

    @router.get(MODEL_SETTINGS_PATH)
    def read_settings() -> _ModelSettings:
        return _resolve_settings()

    @router.post(MODEL_SETTINGS_PATH)
    def save_settings(selection: Annotated[_Selection, Depends(_read_selection)]) -> _ModelSettings:
        return _resolve_settings(selection)

    return router
