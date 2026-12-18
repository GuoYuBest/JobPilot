"""本机文本辅助接口。只允许提交任务种类和待整理的原文。"""

import logging
from typing import Annotated, get_args

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from backend.config import get_local_llm
from backend.config.settings import LocalModel
from backend.llm import LlmOutputError, LlmUnavailableError
from workbench.logger.event_labels import is_model_label
from workbench.monitor.assistance import (
    Assistance,
    AssistanceBusyError,
    AssistTask,
    assist,
    get_assist_models,
)

from .json_body import read_json_body

ASSIST_PATH = "/api/assist"
_logger = logging.getLogger("uvicorn.monitor")


class AssistInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    task: AssistTask
    text: str = Field(min_length=1, max_length=4000)

    @field_validator("text")
    @classmethod
    def _check_text(cls, text: str) -> str:
        if not text.replace("\ufeff", "").strip() or "\x00" in text:
            raise ValueError("请输入有效文本。")
        return text


class AssistModels(BaseModel):
    agent_model: LocalModel | None = None
    models: dict[AssistTask, LocalModel] = Field(min_length=len(get_args(AssistTask)))


async def _read_input(request: Request) -> AssistInput:
    # 4000 个非 BMP 字符即使全部以 JSON 代理对转义也能容纳。
    return await read_json_body(
        request,
        AssistInput,
        max_bytes=64 * 1024,
        too_large="请求超过 64 KiB，请缩短辅助任务原文。",
        invalid="请选择有效的辅助任务并提供 1 至 4000 个字符的非空文本。",
    )


def create_assist_router() -> APIRouter:
    router = APIRouter()

    @router.get(ASSIST_PATH, response_model_exclude_none=True)
    def models() -> AssistModels:
        try:
            models = get_assist_models()
            # 辅助任务可单独覆盖模型，不能据此推断本机 Agent 的配置。
            try:
                name = get_local_llm().require_ollama()
            except (OSError, ValueError):
                return AssistModels(models=models)
            return AssistModels(
                models=models,
                agent_model=name if is_model_label("gemma.requested", name, "requested") else None,
            )
        except (OSError, ValueError, RuntimeError) as error:
            _logger.error("辅助模型配置不可用 | type=%s", type(error).__name__)
            raise HTTPException(503, "无法读取辅助任务配置，请检查本机设置。") from None

    @router.post(ASSIST_PATH)
    def run(document: Annotated[AssistInput, Depends(_read_input)]) -> Assistance:
        try:
            result = assist(document.task, document.text)
            if result.task != document.task:
                raise LlmOutputError("任务与响应不一致")
            return result
        except AssistanceBusyError:
            raise HTTPException(409, "本机模型正在处理其他任务，请稍后再试。") from None
        except LlmOutputError:
            raise HTTPException(502, "模型未返回完整有效的辅助结果。") from None
        except LlmUnavailableError:
            raise HTTPException(503, "本机模型不可用，请检查 Ollama 和模型配置。") from None
        except (OSError, ValueError, RuntimeError) as error:
            _logger.error("辅助任务不可用 | type=%s", type(error).__name__)
            raise HTTPException(503, "辅助任务未完成，请检查本机设置。") from None

    return router
