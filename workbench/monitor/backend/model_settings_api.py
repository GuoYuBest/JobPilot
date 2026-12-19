"""工作台模型选择。只读本机模型清单，不触发推理或调度。"""

import logging
from time import monotonic
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from backend.config import (
    AgentProvider,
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
    gemma_retrieval: bool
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
        settings = _ModelSettings(
            **current.model_dump(), models=models, ollama_available=is_available
        )
        if selection is None:
            return settings
        is_new_assistant = selection.assistant_model != current.assistant_model
        is_new_gemma = selection.agent_provider == "gemma" and current.agent_provider != "gemma"
        is_new_retrieval = selection.gemma_retrieval and (
            not current.gemma_retrieval or (is_new_assistant and current.retrieval_override is None)
        )
        if is_new_assistant and selection.assistant_model is None:
            raise HTTPException(422, "请选择本机辅助模型。")
        if not is_available and (is_new_assistant or is_new_gemma or is_new_retrieval):
            raise HTTPException(503, "无法核实本机模型清单，请检查 Ollama。")
        if is_new_assistant and selection.assistant_model not in models:
            raise HTTPException(422, "所选辅助模型不在本机对话模型清单中。")
        if is_new_gemma and current.gemma_model not in models:
            raise HTTPException(422, "配置的 Gemma 不在本机对话模型清单中。")
        if is_new_retrieval:
            retrieval = current.retrieval_override or selection.assistant_model
            try:
                get_local_llm().model_copy(update={"model": retrieval}).require_gemma()
            except ValueError:
                raise HTTPException(422, "辅助代码检索需要本机 Gemma 模型。") from None
            if retrieval not in models:
                raise HTTPException(422, "代码检索使用的 Gemma 不在本机对话模型清单中。")
        if monotonic() - started >= 10:
            raise HTTPException(503, "核对设置超时，未保存。请刷新后重试。")
        saved = save_model_preferences(
            agent_provider=selection.agent_provider,
            assistant_model=selection.assistant_model,
            gemma_retrieval=selection.gemma_retrieval,
            revision=selection.revision,
        )
        return settings.model_copy(update=saved.model_dump())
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
